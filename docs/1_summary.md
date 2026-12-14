# Vela - Architecture Summary (v0.3.0)

## 1. System Overview

Vela  is a platform that executes WebAssembly (WASM) modules inside AWS Nitro Enclaves (TEE), with encrypted state management and blockchain-based coordination. Users submit requests on-chain; the system processes them securely off-chain and posts signed results back to the blockchain.

```
                                 ┌──────────────────────────────────┐
                                 │         Blockchain (EVM)         │
                                 │  Set of smart contracts:         │
                                 │  ProcessorEndpoint (requests,    │
                                 │    state updates, fees)          │
                                 │  TeeAuthenticator (TEE identity  │
                                 │    and signature verification)   │
                                 │  AuthorityRegistry (authority    │
                                 │    permissions)                  │
                                 └────────┬──────────▲──────────────┘
                                          │          │
                              fetch requests    submit state updates
                                          │          │
┌─────────────────────────────────────────▼──────────┴──────────────────┐
│                    Secure Processor Manager                           │
│                    (runs outside enclave)                             │
│                                                                       │
│  ┌──────────────┐   ┌────────────────┐   ┌────────────────────────┐   │
│  │  Blockchain  │   │  Executor      │   │  Storage (LevelDB)     │   │
│  │  Client      │   │  Client        │   │  - versioned app state │   │
│  │  (RPC)       │   │  (TCP/VSock)   │   │  - WASM bytecode       │   │
│  └──────────────┘   └───────┬────────┘   │  - keyset recovery     │   │
│                              │           └────────────────────────┘   │
│  ┌──────────────────────────────────────────────────────────────────┐ │
│  │  Log Server (centralized logging with optional file rotation)    │ │
│  └──────────────────────────────────────────────────────────────────┘ │
│  ┌──────────────────────────────────────────────────────────────────┐ │
│  │  Admin Interface (MANAGER_ADMIN_PORT)                            │ │
│  └──────────────────────────────────────────────────────────────────┘ │
└──────────────────────────────┼────────────────────────────────────────┘
                               │ bidirectional messages
                               │ (JSON over VSock/TCP)
┌──────────────────────────────▼────────────────────────────────────────┐
│                    WASM Executor (AWS Nitro Enclave)                  │
│                                                                       │
│  ┌──────────────┐   ┌───────────────────┐   ┌─────────────────────┐   │
│  │  Enclave     │   │  Wasmtime Runtime │   │  Crypto Operations  │   │
│  │  KeySet      │   │  (WASM execution) │   │  - AES-256 state    │   │
│  │  - AES state │   │                   │   │  - P521 ECDH events │   │
│  │  - secp256k1 │   │  ┌─────────────┐  │   │  - secp256k1 sign   │   │
│  │    signing   │   │  │ WASM Guest  │  │   └─────────────────────┘   │
│  │  - P521 comm │   │  │ Application │  │                             │
│  └──────────────┘   │  └─────────────┘  │                             │
│                     └───────────────────┘                             │
└───────────────────────────────────────────────────────────────────────┘
```

---

## 2. Main Components

### 2.1 Smart Contracts (Blockchain Layer)

The on-chain layer coordinates request submission, TEE attestation and state management.

`ProcessorEndpoint`, `TeeAuthenticator` and `AuthorityRegistry` are deployed behind UUPS proxies and configured through `initialize(...)` rather than constructors. Always use the **proxy** address — it stays the same across contract upgrades. (In dev mode, `TEE_NO_ATTESTATION=true`, the deployer uses a non-proxied `NoAttestationTeeAuthenticator`.) The contracts target the `cancun` EVM version, so the chain must be at the Cancun hardfork or later; Vela is deployed on Base (Base Sepolia for testing).

#### ProcessorEndpoint

The primary contract. Manages the request queues and processes state updates. To stay under the EIP-170 contract size limit, off-hot-path entry points live in a separate `ProcessorEndpointExtension` contract, reached via `delegatecall` with the same ABI (its address is exposed by `extension()`).

- **Request queues**: each application has its own queue. Trigger (`TRUSTPROCESS`) requests and deploys go into global queues that are served first; applications are then served round-robin. Within one application requests are processed in submission order, but not across applications. The Manager reads the next batch via `getPendingRequestsWithStateRoot(maxCount)`; single requests can be looked up with `requestById(id)`.

- **Request submission** (`submitRequest`): Users enqueue `PROCESS`, `DEANONYMIZATION` or `ASSOCIATEKEY` requests. Each request carries an application ID, request type, encrypted payload, a token address (`0x0` = native ETH), an asset amount, and a max fee. Every submission entry point also takes a `protocolVersion`, which must be `0` (`PROTOCOL_VERSION`; any other value reverts with `InvalidProtocolVersion`) — see [5_wasm-host-abi.md §5.3](5_wasm-host-abi.md#53-protocolversion). `DEPLOYAPP` and `TRUSTPROCESS` are rejected here (`InvalidRequestType`) — deployments use a separate entry point, and `TRUSTPROCESS` requests are created only by the `ProcessorEndpoint` itself, during `stateUpdate`, when the app's trigger contract returns a non-empty payload.
- **Meta-transaction submission** (`submitRequestFor`): A facilitator submits a `PROCESS` or `ASSOCIATEKEY` request on behalf of an end user. The user signs an EIP-712 authorization (`REQUEST_AUTHORIZATION_TYPEHASH`) covering `sender`, protocol version, application ID, request type, payload hash, token address, asset amount, nonce, and deadline; the facilitator pays gas and the fee via `msg.value`. Per-user nonces (`facilitatorNonces[sender]`) provide replay protection and are readable via the public getter `facilitatorNonces(user)`. ERC-20 asset transfer uses EIP-2612 `permit` + `transferFrom` — the `depositPermit` field decodes to `(uint8 v, bytes32 r, bytes32 s)`. The resulting `PendingRequest.sender` is the end user; `PendingRequest.facilitator` is the caller.
- **Deploy submission** (`submitDeployRequest`): Restricted to addresses with `DEPLOYER_ROLE`. Takes a protocol version and a deploy descriptor payload referencing the WASM artifact by its `sha256`. A unique `applicationId` is derived from the request ID for each deploy. A `submitDeployRequestWithTrigger` variant additionally wires the app to an external trigger contract, whose non-empty `getTrustProcessPayload` return makes the endpoint enqueue a `TRUSTPROCESS` request.
- **State update** (`stateUpdate`): Called by the Manager after execution. Verifies the TEE signature, updates the on-chain state root, emits encrypted events, processes withdrawals and refunds via pull-payment claims and sends calls to the app's trigger contract, if present. The TEE also reports success/failure inline via `errorCode` + `errorMsg`. The contract enforces the round-robin turn: updating an application other than the selected one reverts with `ApplicationNotSelected`, and skipping a non-empty priority queue reverts with `PriorityQueueNotServed`. Queue heads younger than `selectionGrace` (default 60 s, set via `updateSelectionGrace`) are ignored when checking the turn.
- **Batch state update** (`batchStateUpdate`): Settles up to `MAX_BATCH_SIZE` requests of one application in a single transaction, with one TEE signature over all entries. Emits `BatchProcessed(applicationId, entryHashes)`, and each request still emits its own `RequestCompleted`, `UserEvent`, `AppEvent`, `Refund` and `Withdrawal` events. Trigger requests, deploys and requests of apps with a trigger contract are always settled one per transaction.
- **Claims** (`claim`, `pendingClaims`): Withdrawal and refund amounts are credited to per-token pull-payment balances; recipients call `claim(tokenAddress, payee)` to collect.
- **ERC-20 support**: For non-ETH tokens the caller must `approve` the `ProcessorEndpoint` up to `assetAmount` before calling `submitRequest`; tokens are pulled via `safeTransferFrom`. Only tokens in the `TokenAllowlist` are accepted — a standalone contract passed to `ProcessorEndpoint.initialize` (exposed as `tokenAllowlist()`), rather than internal endpoint state.
- **Access control**: `UPDATE_STATUS_ROLE` for state updates; `DEPLOYER_ROLE` for deploy submissions; `ADMIN` for configuration; `RESET_OPERATOR` for the admin reset functions. `ADMIN` and `UPDATE_STATUS_ROLE` can be rotated and revoked.
- **Admin reset** (`adminReset`, `adminResetApps`): Queue/app reset restricted to `RESET_OPERATOR`. Testnet/dev only — the role can only be granted at initialization and is permanently disabled in production (`initialize` is passed `resetOperator = address(0)`).

Key data structures:
```solidity
struct PendingRequest {
    uint256 timestamp;
    address tokenAddress;     // 0x0 = ETH
    uint256 assetAmount;      // business asset amount (deposit for PROCESS / 0 for others)
    uint256 maxFeeValue;
    bytes32 requestId;
    bytes   payload;
    address sender;
    address facilitator;      // address(0) for direct submissions, facilitator address for meta-tx
    uint64  applicationId;
    uint8   protocolVersion;
    RequestType requestType;  // DEPLOYAPP | PROCESS | DEANONYMIZATION | ASSOCIATEKEY | TRUSTPROCESS
}

struct WithdrawalRequest {
    address tokenAddress;     // 0x0 = ETH
    address payable receiver;
    uint256 amount;
}
```

Events: `RequestSubmitted` (carries `facilitator`), `RequestCompleted`, `DeployRequestSubmitted`, `DeployRequestCompleted`, `StateRootUpdate`, `UserEvent` (encrypted, per-user), `AppEvent` (plaintext, application-level), `Refund` (with `tokenAddress`), `Withdrawal` (with `tokenAddress`), `ReportGenerated`, `PaymentWithdrawn`, `TriggerExecuted`, `TriggerWithdraw`, `BatchProcessed`, `SelectionGraceUpdated`.

#### TeeAuthenticator

Manages TEE identity. Verifies AWS Nitro Enclave attestation documents against expected PCR0 values and registers the TEE's signing address and P521 public key. In development mode, a `NoAttestationTeeAuthenticator` variant is used to bypass Nitro attestation requirements.

- **Multi-step attestation** (`updateTeeStep1`..`4`): Breaks large attestation verification across multiple transactions to fit gas limits.
- **Signature verification** (`checkSignature`, `checkBatchSignature`): Called by ProcessorEndpoint during `stateUpdate` / `batchStateUpdate`. Recovers the signer from an ECDSA signature and verifies it matches the registered TEE address.

Each request in an update produces an **entry hash** (keccak256 of its ABI-encoded fields); the TEE signs the concatenation of all entry hashes once (EIP-191 personal_sign). For a single request this is the same signature as signing its entry hash alone. Each entry hash covers: `applicationId`, `prevStateRoot`, `newStateRoot`, `processedRequestId`, `hash(userEvents)`, `hash(userEventSubTypes)`, `hash(appEvents)`, `hash(appEventSubTypes)`, `hash(withdrawalRequests)`, `refundAmount`, `applicationFee`, `errorCode`, `errorMsg`. UserEvents and AppEvents are hashed separately, and each kind contributes a data hash plus a subtype hash.

#### AuthorityRegistry & DefaultAuthority

Controls which addresses can submit deanonymization requests per application. Uses a registry/strategy pattern: each application can have a custom authority checker, with a default allowlist fallback.

### 2.2 Secure Processor Manager

The Manager runs outside the enclave and orchestrates the entire execution flow.

**Startup sequence:**
1. Load configuration (env vars / `.conf` file)
2. Connect to blockchain (Ethereum RPC)
3. Initialize versioned LevelDB storage
4. Connect to Executor (TCP or VSock)
5. Complete keyset handshake with Executor
6. Start log server (centralized log collection with optional file rotation)
7. Start admin interface (if `MANAGER_ADMIN_PORT` is configured)
8. Start polling loop

**Main processing loop** (`pollBlockchain`):
```
every N seconds:
  1. Fetch up to MAX_BATCH_SIZE pending requests of the contract-selected application
     (getPendingRequestsWithStateRoot), plus that application's on-chain state root
  2. Compare on-chain state root with local state root
     - If mismatch: detect chain reorg → rollback or fatal
  3. Route by type:
     - Deploy (always alone) → send WASM to Executor, store initial state
     - Process / Deanonymize / AssociateKey / TrustProcess → load state + WASM,
       send the whole batch to the Executor in one round-trip
  4. Store the final encrypted state in LevelDB
  5. Submit all signed UpdatePayloads with one batchStateUpdate transaction
  6. Failed requests are settled on-chain with errorCode + errorMsg; if the Executor stops
     early (hard failure) the remaining requests stay pending and are retried next poll
```

**Key interfaces:**

| Interface | Purpose |
|-----------|---------|
| `blockchain.Client` | Fetch requests, submit state updates (success or error) |
| `communication.ExecutorClient` | Send process/deploy requests, handle keyset handshake |
| `storage.DataLayer` | Store/retrieve versioned state, WASM bytecode, keyset recovery |

**Storage layer** (Versioned LevelDB):
- Each state update creates a new version (ID = SHA256 of encrypted state)
- Retains last N versions for rollback on chain reorganization
- Non-versioned storage for enclave keyset recovery data

**Log server**:
- Centralized log collection from both Manager and Executor
- Optional file rotation with configurable parameters:
  - `LOG_SERVER_FILE_ROTATION` — enable/disable rotation
  - `LOG_SERVER_FILE_MAX_SIZE_MB` — max size per file
  - `LOG_SERVER_FILE_MAX_BACKUPS` — number of rotated files to keep
  - `LOG_SERVER_FILE_MAX_AGE_DAYS` — max age before deletion
  - `LOG_SERVER_FILE_COMPRESS` — compress rotated files

**Admin interface**:
- Exposed on `MANAGER_ADMIN_PORT`
- Configurable request timeout via `MANAGER_ADMIN_COMMUNICATION_PARAMS_REQUEST_TIMEOUT_SEC`

### 2.3 WASM Executor

The Executor runs inside the AWS Nitro Enclave (TEE) and handles all cryptographic operations and WASM execution.

**Enclave KeySet** — three keys generated on first start and recovered on restart:

| Key | Type | Purpose |
|-----|------|---------|
| `StateKey` | AES-256 | Encrypt/decrypt application state |
| `SigningKey` | secp256k1 | Sign update payloads (verified on-chain) |
| `CommunicationKey` | P-521 (ECDH) | Encrypt events, payloads, and reports |

**Keyset recovery** — controlled by `EXECUTOR_KEYSET_RECOVERY_TYPE`:

| Value | Mode | Description |
|-------|------|-------------|
| `0` | Fixed keys | Use keys from environment variables (`EXECUTOR_FIXED_SIGNING_KEY`, `EXECUTOR_FIXED_COMMUNICATION_KEY`, `EXECUTOR_FIXED_STATE_KEY`). Used for local development. |
| Other | Recovery handshake | Restore keys from encrypted recovery data stored by the Manager (production mode). |

**Keyset handshake** (on connection):
1. Executor asks Manager for stored recovery data
2. If found: restore keys from encrypted recovery blob
3. If not found: generate new keyset, send encrypted recovery to Manager for storage

**Request processing pipeline** (`HandleBatchProcessRequest`, run for each request of a batch in order, each one starting from the state left by the previous one):
```
1. Decrypt application state (AES-256 with StateKey); reject it if larger than EXECUTOR_MAX_APP_STATE_SIZE
2. Deserialize into AppData (state + user key store)
3. If assetAmount > 0: call WASM deposit()
4. If AssociateKey: register sender's P521 public key (+ optional encrypted subtype seed)
5. Otherwise (Process or Deanonymize):
   - decrypt payload (ECDH)
   - call WASM process_request() with requestType parameter
   - the WASM app uses requestType to route internally
6. Encrypt new state (AES-256), compute state root (SHA256)
7. For each `PlainEvent` entry, if the target user has provided a subtype seed, compute eventSubType
8. Encrypt `PlainEvent` entries using recipient P521 public keys (ECDH → AES-GCM); `AppEvent` entries pass through as plaintext
9. If Deanonymize: validate that report data is present in the response
10. Compute the entry hash of the UpdatePayload
After the last request: sign all entry hashes once with the secp256k1 SigningKey and
return the UpdatePayloads + batch signature + final encrypted ApplicationState + optional DeanonymizationReports
```

Each WASM call runs on a fresh guest instance. Each request is bounded by `EXECUTOR_GUEST_EXECUTION_TIMEOUT_MS` (default 10 s), one budget covering module instantiation (including any WASM start section) and every guest call the request makes; a guest that exceeds it is interrupted and the request fails on-chain with `WASM_INTERNAL` (`guest execution timed out`). A new state larger than `EXECUTOR_MAX_APP_STATE_SIZE` (default 10 MiB) fails the request with `REQUEST_FUNC_FAILED` (`APP_STATE_TOO_LARGE`) and leaves the state unchanged. See [4.9](#49-application-side-constraints).

---

## 3. Application Flow (End-to-End)

### 3.1 Deploy Application

A deploy has two phases: off-chain WASM artifact upload, then on-chain `submitDeployRequest`.

1. The deployer (must hold `DEPLOYER_ROLE`) uploads the WASM binary to the Authority Service, which stores it in the shared artifact folder keyed by `sha256(wasm)`. This must happen before the Manager picks up the deploy request, or the deploy fails on-chain with `wasm module is empty`.
2. The deployer calls `submitDeployRequest(protocolVersion, payload)` on `ProcessorEndpoint`, where `payload` is a JSON deploy descriptor: `{ "mode": "artifact_ref", "artifactId": "sha256:<hex>", "wasmSha256": "<hex>", "constructorParams": … }`. Both hashes are the same 64 lower-case hex digits and unknown fields are rejected; see [5_wasm-host-abi.md §5](5_wasm-host-abi.md#5-deploying-artifact-upload-and-deploy-descriptor) for the upload endpoint and the full rules.
3. The contract derives a fresh `applicationId` from the request hash and enqueues the deploy.

To wire the app to an external trigger contract (for the `TRUSTPROCESS` / `trusted_request` flow), the trigger contract must be deployed **before** the deploy request, and the deployer calls `submitDeployRequestWithTrigger(protocolVersion, payload, trigger)` instead of `submitDeployRequest`, passing the already-deployed trigger contract address.

```
Deployer                 Blockchain              Manager                Executor
  │                          │                      │                      │
  │─ (upload WASM to         │                      │                      │
  │   Authority Service)     │                      │                      │
  │                          │                      │                      │
  │─ submitDeployRequest ───>│                      │                      │
  │   (deploy descriptor     │                      │                      │
  │    payload, maxFee)      │                      │                      │
  │                          │<── poll ─────────────│                      │
  │                          │── PendingRequest ───>│                      │
  │                          │                      │── load WASM by sha256│
  │                          │                      │── SendDeployApp ────>│
  │                          │                      │                      │─ compile WASM
  │                          │                      │                      │─ call deploy()
  │                          │                      │                      │─ encrypt initial state
  │                          │                      │                      │─ sign payload
  │                          │                      │<─ UpdatePayload ─────│
  │                          │                      │<─ ApplicationState ──│
  │                          │                      │                      │
  │                          │                      │── store state+WASM   │
  │                          │<── stateUpdate ──────│   in LevelDB         │
  │                          │── verify sig ────────│                      │
  │                          │── update state root  │                      │
  │<── DeployRequestCompleted│                      │                      │
```

### 3.2 Process Request (Standard)

```
User                     Blockchain              Manager                Executor
  │                          │                      │                      │
  │─ submitRequest(PROCESS) ─>│                      │                      │
  │   (encrypted payload,     │                      │                      │
  │    tokenAddress,          │                      │                      │
  │    assetAmount, maxFee)   │                      │                      │
  │                          │<── poll ──────────────│                      │
  │                          │── PendingRequest ────>│                      │
  │                          │                      │── load state+WASM    │
  │                          │                      │   from LevelDB       │
  │                          │                      │── SendProcessReq ───>│
  │                          │                      │                      │─ decrypt state (AES)
  │                          │                      │                      │─ if deposit: call WASM deposit()
  │                          │                      │                      │─ decrypt payload (ECDH)
  │                          │                      │                      │─ call WASM process_request()
  │                          │                      │                      │─ encrypt new state
  │                          │                      │                      │─ encrypt events
  │                          │                      │                      │─ sign payload
  │                          │                      │<─ UpdatePayload ─────│
  │                          │                      │<─ ApplicationState ──│
  │                          │                      │                      │
  │                          │                      │── store new state    │
  │                          │<── stateUpdate ──────│   in LevelDB         │
  │                          │── emit UserEvent(s)  │                      │
  │                          │── emit AppEvent(s)   │                      │
  │                          │── process withdrawals│                      │
  │<── RequestCompleted ─────│                      │                      │
  │<── UserEvent(encrypted) ─│                      │                      │
  │<── AppEvent(plaintext) ──│                      │                      │
```

### 3.3 Process Request with Trigger Contract

When an app is deployed with a trigger contract (via `submitDeployRequestWithTrigger`, see [3.1](#31-deploy-application)), a normal request can spawn a follow-up `TRUSTPROCESS` request that runs the app's `trusted_request` export. Nothing external fires the trigger directly — it is invoked **on-chain as a side effect of finalizing any successful request** (`PROCESS`, `ASSOCIATEKEY`, `DEANONYMIZATION`, or a prior `TRUSTPROCESS`) for that app. A request that settles as failed never reaches the trigger: no callback runs and no `TRUSTPROCESS` is enqueued.

The trigger callbacks all run inside `stateUpdate`, in strict order, each in an isolated `try/catch` so a reverting trigger can never block the state update:

1. **Claim** — withdrawals directed to the trigger address are pushed into the trigger contract (funds "unshielded" to the trigger).
2. **`execute(appEventData)`** — the app-level plaintext events (`AppEvent`s) from the WASM run are handed to the trigger; emits `TriggerExecuted`.
3. **`withdraw()`** — a non-overridable sweep returns all ERC-20 + ETH balances from the trigger back to the endpoint's custody (funds "re-shielded").
4. **`getTrustProcessPayload(...)`** — the trigger returns a `bytes` payload. A **non-empty** return enqueues a new `TRUSTPROCESS` request; empty means none. Emits `TriggerWithdraw`.

The `TRUSTPROCESS` request goes into a **separate, higher-priority trigger queue**: `getPendingRequestsWithStateRoot` serves trigger requests before deploys and normal ones, and each is settled in its own transaction (never batched). The Executor treats it specially — the payload is clear text (**not** ECDH-decrypted), the min-fee check is skipped, and the application fee is `0` (authenticity is established on-chain, not by an end-user signature). It is routed to the WASM `trusted_request` export, which receives **no sender and no `requestType`**. Its `stateUpdate` can invoke the trigger again, so the round-trip can chain.

```
Trigger contract          Blockchain              Manager                Executor
  │                          │                      │                      │
  │  (a normal request for the app succeeds and reaches stateUpdate)       │
  │                          │<── stateUpdate ──────│                      │
  │                          │── credit withdrawals │                      │
  │<── claim (unshield) ─────│                      │                      │
  │<── execute(appEventData) │                      │                      │
  │── TriggerExecuted ──────>│                      │                      │
  │<── withdraw() (reshield) │                      │                      │
  │── returned/failed ──────>│                      │                      │
  │<── getTrustProcessPayload│                      │                      │
  │── trustedPayload ───────>│                      │                      │
  │                          │── TriggerWithdraw    │                      │
  │                          │  if payload != empty:│                      │
  │                          │── enqueue TRUSTPROCESS│  (trigger queue)    │
  │                          │   (RequestSubmitted)  │                      │
  │                          │                      │                      │
  │                          │<── poll (trigger ────│                      │
  │                          │     queue first)     │                      │
  │                          │── PendingRequest ───>│                      │
  │                          │  (TRUSTPROCESS)      │── load state+WASM    │
  │                          │                      │── SendProcessReq ───>│
  │                          │                      │                      │─ decrypt state (AES)
  │                          │                      │                      │─ payload passed as-is
  │                          │                      │                      │   (no ECDH decrypt)
  │                          │                      │                      │─ call WASM trusted_request()
  │                          │                      │                      │   (no sender, no requestType)
  │                          │                      │                      │─ encrypt new state / events
  │                          │                      │                      │─ sign payload (fee = 0)
  │                          │                      │<─ UpdatePayload ─────│
  │                          │                      │<─ ApplicationState ──│
  │                          │<── stateUpdate ──────│                      │
  │                          │  (may invoke trigger again → can chain)     │
  │                          │── RequestCompleted    │                      │
```

### 3.4 Associate Key

Before a user can receive encrypted events or submit encrypted payloads, they register their P-521 public key on-chain via an `ASSOCIATEKEY` request. The payload is either the raw 133-byte uncompressed public key, or 226 bytes = public key || encrypted subtype seed (when the user opts in to privacy-preserving event sub-types derived from an HMAC'd seed). The Executor stores the key (and, if provided, the seed) in the user key store (part of AppData). Subsequent event encryption uses this key via ECDH.

### 3.5 Deanonymization

An authorized authority submits a `DEANONYMIZATION` request. The Executor passes the request to `process_request()` with `requestType = Deanonymize`. The WASM application uses the `requestType` parameter to determine that a deanonymization report is needed and returns the report data in the `ProcessResult.Report` field. The Executor validates that report data is present, encrypts it with the authority's P-521 public key, and stores it. The Manager stores the encrypted report on the filesystem. The authority retrieves it via the Authority Service HTTP API (`GET /nonce` + `POST /getreport`).

---

## 4. WASM Guest Interface

To develop a new WASM application for Vela CCE, you implement a TinyGo program that exports specific functions, compile it to WASM with `tinygo build -target=wasi`, and deploy it on-chain.

This section uses Go examples. For the language-neutral contract — input and result encodings, memory ownership, fees, deploy descriptor, re-execution and finality — see [5_wasm-host-abi.md](5_wasm-host-abi.md).

### 4.1 Required Exports

The WASM module must export these functions:

#### `deploy(appId: i64, paramsPtr: *byte, paramsLen: i32) -> *byte`

Called once when the application is deployed on-chain. Receives the JSON-encoded constructor parameters extracted by the Executor from the deploy descriptor's `constructorParams` field, and returns the initial state.

```go
//export deploy
func deploy(appId int64, paramsPtr *byte, paramsLen int32) *byte {
    paramsJSON := utils.PtrToString(paramsPtr, paramsLen)
    result := myapp.Deploy(appId, paramsJSON)
    return types.SerializeAndWriteResult(result)
}
```

Returns `DeployResult`:
```go
type DeployResult struct {
    State []byte   `json:"state"`   // JSON-serialized initial state
    Fuel  *Uint256 `json:"fuel"`    // Fuel units consumed
    Error string   `json:"error,omitempty"`
}
```

#### `deposit(appId: i64, senderPtr: *byte, senderLen: i32, tokenPtr: *byte, tokenLen: i32, valuePtr: *byte, valueLen: i32, statePtr: *byte, stateLen: i32) -> *byte`

Called when a user sends funds (deposit) with their request. `tokenPtr`/`tokenLen` carry the token address (`0x0` for native ETH, otherwise an allowlisted ERC-20).

```go
//export deposit
func deposit(appId int64, senderPtr *byte, senderLen int32,
             tokenPtr *byte, tokenLen int32,
             valuePtr *byte, valueLen int32,
             statePtr *byte, stateLen int32) *byte {
    sender := types.PtrToAddress(senderPtr, senderLen)
    token  := types.PtrToAddress(tokenPtr, tokenLen)
    value  := types.PtrToUint256(valuePtr, valueLen)
    state  := utils.PtrToString(statePtr, stateLen)
    result := myapp.DepositFunds(sender, token, value, state)
    return types.SerializeAndWriteResult(result)
}
```

Returns `DepositResult`:
```go
type DepositResult struct {
    State     []byte       `json:"state"`               // Updated state
    Events    []PlainEvent `json:"events"`              // Per-user encrypted events
    AppEvents []AppEvent   `json:"appEvents"`           // Application-level plaintext events
    Fuel      *Uint256     `json:"fuel"`                // Fuel consumed
    Error     string       `json:"error,omitempty"`
}
```

#### `process_request(appId: i64, senderPtr: *byte, senderLen: i32, requestType: i32, payloadPtr: *byte, payloadLen: i32, statePtr: *byte, stateLen: i32) -> *byte`

Main processing function. Called for `PROCESS` and `DEANONYMIZATION` requests. The Executor passes the `requestType` parameter so the WASM app can route internally. `ASSOCIATEKEY` is handled entirely by the Executor and does not reach this function.

```go
//export process_request
func process_request(appId int64, senderPtr *byte, senderLen int32,
                     requestType int32,
                     payloadPtr *byte, payloadLen int32,
                     statePtr *byte, stateLen int32) *byte {
    sender  := types.PtrToAddress(senderPtr, senderLen)
    payload := utils.PtrToString(payloadPtr, payloadLen)
    state   := utils.PtrToString(statePtr, stateLen)
    result  := myapp.ProcessRequest(sender, requestType, payload, state)
    return types.SerializeAndWriteResult(result)
}
```

Returns `ProcessResult`:
```go
type ProcessResult struct {
    State       []byte       `json:"state"`              // Updated state
    Events      []PlainEvent `json:"events"`              // Per-user encrypted events
    AppEvents   []AppEvent   `json:"appEvents"`           // Application-level plaintext events
    Withdrawals []Withdrawal `json:"withdrawals"`         // Fund transfers
    Report      []byte       `json:"report,omitempty"`    // Deanonymization report (only for DEANONYMIZATION requests)
    Fuel        *Uint256     `json:"fuel"`                // Fuel consumed
    Error       string       `json:"error,omitempty"`
}
```

When `requestType` is `DEANONYMIZATION` (value 2), the application **must** populate the `Report` field. The Executor validates this: if the request is a deanonymization but `Report` is empty, or if `Report` is non-empty for a non-deanonymization request, the Executor returns an error.

#### `trusted_request(appId: i64, payloadPtr: *byte, payloadLen: i32, statePtr: *byte, stateLen: i32) -> *byte` (optional)

Called for `TRUSTPROCESS` requests, which the `ProcessorEndpoint` enqueues from the payload returned by the app's trigger contract (see `submitDeployRequestWithTrigger`) rather than on behalf of an end user. Unlike `process_request`, it receives **no sender and no `requestType`** — the trusted path never reads a sender, and the request type is implicit. It returns a `ProcessResult`, exactly like `process_request`.

On-chain, the request's `sender` is the trigger contract's address and it carries no asset and no fee. Only the `ProcessorEndpoint` can create it, during `stateUpdate`, from the registered trigger's `getTrustProcessPayload`. The payload is clear text, public, and signed by no user: its only guarantee is that it came from this app's trigger, so validate it like any other input (see [5_wasm-host-abi.md §6](5_wasm-host-abi.md#6-trusted-requests-and-triggers)).

```go
//export trusted_request
func trusted_request(appId int64, payloadPtr *byte, payloadLen int32,
                     statePtr *byte, stateLen int32) *byte {
    payload := utils.PtrToString(payloadPtr, payloadLen)
    state   := utils.PtrToString(statePtr, stateLen)
    result  := myapp.TrustedRequest(payload, state)
    return types.SerializeAndWriteResult(result)
}
```

Only apps that opt into the trigger flow need to export this. If a `TRUSTPROCESS` request reaches an app that does not export `trusted_request`, the Executor fails the request with `trusted_request function not found`. The reference `vela-nova` app does not implement it.

#### `allocate` and `deallocate`

Memory management functions. These must be implemented in the WASM module's `utils` package. They manage memory allocation and deallocation for data exchange between host and guest.

```go
//export allocate
func allocate(size int32) int32        // allocates memory in WASM linear memory

//export deallocate
func deallocate(ptr *byte, size int32) // frees previously allocated memory
```

The `utils` package also provides `BytesToPtr` for returning results (4-byte little-endian length prefix + data) and `PtrToString` for reading host-provided data.

The host owns the input buffers it allocates and frees them with `deallocate` after the call; it also frees the result buffer with `deallocate(offset, 4+length)`. `deallocate` is optional (the host skips it if absent). `allocate` returning `0` fails the request, and empty inputs are passed as pointer `0`, length `0` without calling `allocate`.

#### `get_memory_stats() -> *byte` (optional)

Returns memory allocation statistics. Useful for debugging.

### 4.2 Types

Common WASM types are provided by the shared library `github.com/HorizenOfficial/vela-common-go/wasm/types`. This library defines the core types (`Address`, `Uint256`, `PlainEvent`, `AppEvent`, `Withdrawal`, result structs) and helper functions (`SerializeAndWriteResult`, `PtrToAddress`, `PtrToUint256`). The utility functions (`PtrToString`, `BytesToPtr`, `allocate`/`deallocate`, `get_allocated_memory_stats`, logging) are in `vela-common-go/wasm/utils`.

The WASM guest module still communicates with the host via JSON serialization — both sides define compatible types independently. In that JSON, byte slices (`state`, `data`, `report`) are base64 strings, `Uint256` and `Address` values are `"0x…"` hex strings, and `eventSubType` is an array of 32 numbers; the full field table is in [5_wasm-host-abi.md §3.2](5_wasm-host-abi.md#32-result-json). The guest cannot import host packages (e.g., `go-ethereum`), but it now shares type definitions with other WASM applications through the common library.

**Core types** (defined in `vela-common-go/wasm/types`):

| Type | Description |
|------|-------------|
| `Address` | 20-byte Ethereum address (`[20]byte`). JSON: `"0x..."` hex string. |
| `Uint256` | 256-bit unsigned integer (`[4]uint64`). JSON: `"0x..."` hex string. Supports `Add`, `Sub`, `Cmp`, `AddOverflow`, `SubOverflow`, `Mul64`, `Add64`, `IsZero`, `Eq`, `SetHex`, `ToHex`. Custom implementation (no `math/big` in TinyGo). |
| `PlainEvent` | Per-user encrypted event: `UserID` (Address), `EventSubType` ([32]byte — the on-chain `bytes32` indexed subtype), `Data` ([]byte). Executor encrypts `Data` with the target user's P-521 key. |
| `AppEvent` | Application-level plaintext event (not encrypted, visible on-chain): `EventSubType` ([32]byte — the on-chain `bytes32` indexed subtype), `Data` ([]byte). Emitted via the `AppEvent` contract event. |
| `Withdrawal` | Withdrawal instruction: `TokenAddress` (Address — `0x0` = ETH), `DestinationAddress` (Address), `Amount` (*Uint256). |

**Helper functions** (defined in `vela-common-go/wasm/types`):

| Function | Description |
|----------|-------------|
| `SerializeAndWriteResult(result)` | Serialize result to JSON and allocate in WASM memory |
| `PtrToAddress(ptr, len)` | Convert WASM pointer to `*Address` |
| `PtrToUint256(ptr, len)` | Convert WASM pointer to `*Uint256` |

**Utility functions** (defined in `vela-common-go/wasm/utils`):

| Function | Description |
|----------|-------------|
| `PtrToString(ptr, len)` | Convert WASM pointer to Go string |
| `BytesToPtr(data)` | Convert Go byte slice to WASM pointer (4-byte length prefix + data) |
| `LogError/Warn/Info/Debug/Trace(fmt, args...)` | Logging with prefixes (ERR/WRN/INF/DBG/TRC), captured by host via WASI stdout pipe |

### 4.3 Request Types

The Executor routes requests by type to the appropriate WASM export:

| Value | Type | Submitted via | WASM Export Called |
|-------|------|--------------|-------------------|
| 0 | `DEPLOYAPP` | `submitDeployRequest` / `submitDeployRequestWithTrigger` (DEPLOYER_ROLE only) | `deploy` |
| 1 | `PROCESS` | `submitRequest` | `deposit` (if `assetAmount > 0`) + `process_request(requestType=1)` |
| 2 | `DEANONYMIZATION` | `submitRequest` (AuthorityRegistry-gated) | `process_request(requestType=2)` — app returns report in `ProcessResult.Report` |
| 3 | `ASSOCIATEKEY` | `submitRequest` | None (handled entirely by the Executor) |
| 4 | `TRUSTPROCESS` | `ProcessorEndpoint`, during `stateUpdate`, from the trigger's payload (not `submitRequest`) | `trusted_request` (no sender, no requestType) |

The `requestType` is passed to `process_request` as an `int32` parameter. The WASM application uses it to determine which logic to execute (e.g., standard processing vs. deanonymization report generation). This is a change from earlier versions where deanonymization had a separate WASM export.

`submitRequest` rejects `DEPLOYAPP` and `TRUSTPROCESS` with `InvalidRequestType` — deploys must go through `submitDeployRequest` (which derives a fresh `applicationId` from the request hash), and `TRUSTPROCESS` requests are enqueued by the `ProcessorEndpoint` during `stateUpdate`, from the trigger contract's payload.

### 4.4 State Management

- State is an opaque `[]byte` from the host's perspective — your app defines its own format (typically JSON).
- State is passed as a JSON string to each function and returned as `[]byte` in the result.
- The Executor encrypts state with AES-256 before storing; your app never handles encryption.
- State root = SHA256(encrypted state). Used for on-chain consistency.
- State is versioned in LevelDB, enabling rollback on chain reorganizations.

### 4.5 Events

An application can emit two kinds of events from `deposit` / `process_request`:

**`PlainEvent` (per-user, encrypted):**
- Targets a specific user (`UserID`).
- The Executor encrypts `Data` using the target user's registered P-521 public key (ECDH → AES-GCM).
- Emitted on-chain as `UserEvent(applicationId, requestId, eventSubType, encryptedData)`.
- Users decrypt off-chain using their P-521 private key.

**`AppEvent` (application-level, plaintext):**
- No recipient — intended for public/app-wide signals (e.g. global state notifications).
- `Data` is **not** encrypted and is visible on-chain.
- Emitted as `AppEvent(applicationId, requestId, eventSubType, data)`.
- For apps with a trigger contract, `AppEvent`s are also how the WASM app passes parameters to the trigger: during `stateUpdate` the endpoint hands the app-level events to the trigger's `execute(appEventData)` and `getTrustProcessPayload(...)` callbacks (see [3.3](#33-process-request-with-trigger-contract)), which the trigger decodes to decide what follow-up `TRUSTPROCESS` payload to return.

`EventSubType` is a `bytes32` value emitted as an **indexed** log topic (usable as an indexer/subgraph filter). For `PlainEvent`s, the value the app writes depends on whether the target user registered a subtype seed at `ASSOCIATEKEY` time: if a seed is present, the Executor **overrides** any app-supplied subtype with an HMAC-derived opaque value drawn from the user's seed (privacy-preserving, unlinkable across users), so apps typically leave `EventSubType` as the zero `[32]byte`; if no seed is registered, the app-supplied value is preserved and can be a short ASCII label packed into the first bytes (`[32]byte{'d','e','p','o','s','i','t',0,…}`). For `AppEvent`s the app's value is always used as-is. Design any app-supplied sub-types so they don't leak sensitive information.

### 4.6 Withdrawals

Return `Withdrawal` entries to transfer funds from the contract to a destination address. Each withdrawal specifies a `TokenAddress` (`0x0` for native ETH, or an allowlisted ERC-20 address). The smart contract validates the app's custody balance per token, then credits the destination via pull-payment — recipients call `claim(tokenAddress, payee)` to collect.

### 4.7 Fuel

Every successful result must return a `Fuel` value ≥ 0. Fuel is **self-reported** by the guest (the host does not meter execution) and trusted for the fee:

- **Success**: fee = `max(totalFuel × EXECUTOR_FUEL_PRICE_PER_UNIT, EXECUTOR_MIN_FEE_PER_REQUEST)`, where `totalFuel` is the `deploy` fuel for `DEPLOYAPP`, otherwise the `deposit` fuel plus the `process_request` fuel (`ASSOCIATEKEY` counts as 10). The refund is `maxFeeValue − fee`; if `maxFeeValue` is lower than the fee, the request fails with `INSUFFICIENT_FUEL`.
- **Failure**: the contract charges its `minFeePerRequest` (`MIN_FEE_PER_REQUEST`) and refunds the rest of `maxFeeValue`, plus the deposited asset.
- **`TRUSTPROCESS`**: never charged (`maxFeeValue` and fee are `0`), but the result must still carry `Fuel`.

`maxFeeValue` must be at least `minFeePerRequest` at submission. See [5_wasm-host-abi.md §4](5_wasm-host-abi.md#4-fuel-and-fees).

### 4.8 Deanonymization Reports

When the request type is `DEANONYMIZATION` (value 2), the Executor calls `process_request()` with `requestType=2`. The application **must** populate the `Report` field in the returned `ProcessResult`. The Executor validates that report data is present and encrypts it with the requesting authority's P-521 public key. The authority retrieves it via the Authority Service.

### 4.9 Application-side Constraints

- **TinyGo limitations**: Not all Go stdlib packages are available. Avoid `reflect`-heavy code, `net`, `os` (beyond basics), etc.
- **Stateless execution**: Every guest call runs on a fresh instance, so globals are reset on every call. All state must be serialized/deserialized each call and passed through the state parameter.
- **Determinism**: Results must be deterministic for the same inputs. Avoid `time.Now()`, random number generation, or other non-deterministic operations. The same request can be executed more than once (after a failed settlement or a reorg) and only the settled run counts — see [5_wasm-host-abi.md §7](5_wasm-host-abi.md#7-ordering-re-execution-and-finality).
- **No `_start` / `_initialize`**: The host never calls these WASI entry points; only the module's WASM start section runs, at every instantiation. Each export must work when called directly on a fresh instance.
- **Allowed host imports**: Only these WASI imports may be declared: `args_get`, `args_sizes_get`, `clock_time_get`, `environ_get`, `environ_sizes_get`, `fd_write`, `proc_exit`, `random_get` (what TinyGo emits for a guest that does no I/O). A module declaring anything else is refused before any of its code runs (at deploy, a signed `WASM_INTERNAL` failure) — e.g. linking `time.Sleep` anywhere reachable imports `poll_oneoff`.
- **Execution time**: Each request must finish within `EXECUTOR_GUEST_EXECUTION_TIMEOUT_MS` (default 10 s) — including instantiation, the start section, and both `deposit` and `process_request` when the request carries an asset — or it is interrupted and the request fails.
- **Memory**: Guest linear memory is capped by `EXECUTOR_MAX_GUEST_MEMORY_BYTES` (default and maximum 2 GiB). Implement `allocate`/`deallocate` in your `utils` package. The host manages memory lifecycle via these exports.
- **State size**: The application state is capped by `EXECUTOR_MAX_APP_STATE_SIZE` (default 10 MiB), before and after each call.
- **No panics**: Explicit panics, index-out-of-range, nil dereference and out-of-memory bypass `recover()` and reach the host as a trap. Check inputs and return the `Error` field instead.
- **Logging**: Use `utils.LogError/Warn/Info/Debug/Trace` — output is written to stdout with level prefixes (ERR/WRN/INF/DBG/TRC) and captured by the host via WASI pipes.

---

## 5. Cryptographic Design

| Primitive | Key Type | Purpose |
|-----------|----------|---------|
| AES-256-GCM | Symmetric (32 bytes) | Encrypt application state at rest |
| NIST P-521 (ECDH) | Asymmetric (133 bytes pub) | Encrypt events, payloads, reports (ECDH → HKDF-SHA256 → AES-GCM) |
| secp256k1 (ECDSA) | Asymmetric | Sign update payloads for on-chain verification |
| HKDF-SHA256 | KDF | Derive AES keys from ECDH shared secrets |
| SHA256 | Hash | State root computation |

**Trust boundary**: All key material and cryptographic operations live inside the Nitro Enclave. The Manager only handles encrypted blobs and signed payloads.

---

## 6. Resilience

### Chain Reorganization Handling

1. Manager detects state root mismatch between chain and local storage
2. Scans stored versions for matching state root → confirms reorg
3. Waits `REORG_TIMEOUT` (default 3 min) for chain to stabilize
4. Rolls back LevelDB to matching version
5. Resumes processing from rolled-back state

The Manager reads at the latest block and does not wait for confirmations, so a settlement it has submitted — with its events, refunds and withdrawal credits — can be removed by a reorg, and the request is then executed again. Clients should treat a request's result as final only once the block containing its settlement is final on the chain. See [5_wasm-host-abi.md §7](5_wasm-host-abi.md#7-ordering-re-execution-and-finality).

### Keyset Recovery

On Executor restart, the keyset recovery mechanism (controlled by `EXECUTOR_KEYSET_RECOVERY_TYPE`) restores the keyset. In production, the handshake protocol recovers the keyset from encrypted recovery data stored by the Manager. In development, fixed keys from environment variables are used. This ensures the same signing address and encryption keys are used across restarts, maintaining continuity with on-chain identity.

### Error Handling

- **Transient errors** (WASM failure, invalid payload): Mark request failed on-chain, refund the user (`maxFeeValue` minus the minimum fee, plus any deposited asset), continue polling. The on-chain error message is cut to 100 bytes.
- **Fatal errors** (storage corruption, unrecoverable state mismatch): Shutdown for manual intervention.
- **Blockchain submission errors**: Detect reorg vs. permanent failure; rollback or mark failed accordingly.

---

## 7. Deployment Architecture (Docker Compose)

The local development environment runs the full stack via Docker Compose. All images use the `v0.3.0` tag (overridable via the `VELA_IMAGE_TAG` env var).

### 7.1 Services

| Service | Image | Purpose |
|---------|-------|---------|
| `executor` | `horizen/cce-executor:v0.3.0` | WASM execution inside emulated TEE |
| `manager` | `horizen/cce-manager:v0.3.0` | Orchestration, blockchain polling, state storage |
| `authorityservice` | `horizen/cce-authorityservice:v0.3.0` | Deanonymization report retrieval API |
| `chain` | `horizen/cce-chain:v0.3.0` | Anvil dev chain (Foundry) |
| `deployer` | `horizen/cce-deployer:v0.3.0` | Smart contract deployment (runs once) |
| `subgraph-deployer` | `horizen/cce-subgraph-deployer:v0.3.0` | Subgraph deployment (runs once) |
| `subgraph-node` | `graphprotocol/graph-node` | The Graph indexing |
| `subgraph-postgres` | `postgres:14` | Graph Node database |
| `subgraph-ipfs` | `ipfs/kubo:v0.17.0` | IPFS for subgraph storage |

### 7.2 Networking

Services communicate over an internal Docker network (`pes_network`) with fixed IP addresses:

| Service | IP Address |
|---------|------------|
| Executor | `EXECUTOR_IP_HOST` (default: `10.10.40.10`) |
| Manager | `MANAGER_IP_HOST` (default: `10.10.40.20`) |
| Chain | `CHAIN_RPC_ADDRESS` (default: `10.10.40.30`) |
| Authority Service | `AUTHORITY_SERVICE_IP_ADDRESS` (default: `10.10.40.40`) |

Only the chain RPC (port 8545), authority service (port 8081), and subgraph query endpoint (port 8000) are exposed to the host. The `manager`, `authorityservice`, `chain`, and `subgraph-node` services additionally attach to a second, non-internal `inet` network for outbound access.

### 7.3 Volumes

| Volume | Purpose |
|--------|---------|
| `vela-skit-manager-data` | Manager LevelDB (versioned state) |
| `vela-skit-manager-reports` | Deanonymization reports (shared with authority service) |
| `vela-skit-shared-data` | Shared `/shared-data` directory written by the manager and read by the authority service (a named volume is pinned because the image otherwise declares an anonymous per-container volume) |
| `vela-skit-chain-data` | Anvil blockchain data |
| `vela-skit-logs` | Centralized log files |
| `vela-skit-deploy-data` | Deployed contract addresses (shared across services) |
| `vela-skit-subgraph-postgres` | Graph Node PostgreSQL data |
| `vela-skit-subgraph-ipfs` | Graph Node IPFS data |

### 7.4 Startup Sequence

1. **chain** (Anvil) starts and becomes available
2. **subgraph-postgres**, **subgraph-ipfs** start (Graph Node infrastructure)
3. **deployer** connects to the chain, deploys all smart contracts, writes deployed addresses to `vela-skit-deploy-data`, and exits
4. **subgraph-node** starts, connects to the chain, and becomes healthy
5. **subgraph-deployer** reads deployed contract addresses, generates a local subgraph manifest, deploys the subgraph, and exits
6. **executor** starts and waits for Manager connection
7. **manager** starts, reads deployed contract addresses, connects to the Executor, performs keyset handshake, and begins polling
8. **authorityservice** starts, reads deployed contract addresses, connects to the subgraph

---

## 8. Configuration Reference

### 8.1 Executor Environment Variables

| Variable | Description |
|----------|-------------|
| `CHANNEL_TYPE` | Communication channel: `tcp` (Docker) or `vsock` (Nitro Enclave) |
| `EXECUTOR_IP_HOST` | Executor IP address (used when `CHANNEL_TYPE=tcp`) |
| `EXECUTOR_PORT` | Executor listening port |
| `EXECUTOR_KEYSET_RECOVERY_TYPE` | Keyset recovery mode: `0` = fixed keys from env vars |
| `EXECUTOR_FIXED_SIGNING_KEY` | secp256k1 private key (dev mode only) |
| `EXECUTOR_FIXED_COMMUNICATION_KEY` | P-521 private key (dev mode only) |
| `EXECUTOR_FIXED_STATE_KEY` | AES-256 key (dev mode only) |
| `EXECUTOR_FUEL_PRICE_PER_UNIT` | Wei per fuel unit |
| `EXECUTOR_MIN_FEE_PER_REQUEST` | Minimum fee enforced per request |
| `EXECUTOR_MAX_APP_STATE_SIZE` | Max application state size in bytes, before and after each guest call (default 10 MiB, `0` = no limit) |
| `EXECUTOR_MAX_GUEST_MEMORY_BYTES` | Max linear memory per WASM guest in bytes (`0` = default 2 GiB, which is also the maximum) |
| `EXECUTOR_GUEST_EXECUTION_TIMEOUT_MS` | Wall-clock budget per request in ms, shared by all its guest calls including instantiation (`0` = default 10000, max 300000). Must stay at least 3 s below `MANAGER_COMMUNICATION_PARAMS_REQUEST_TIMEOUT_SEC`, or the executor refuses the manager at handshake |
| `EXECUTOR_COMMUNICATION_PARAMS_REQUEST_TIMEOUT_SEC` | Executor-side request timeout |
| `LOG_SERVER_IP_HOST` | Log server IP (points to Manager) |
| `EXECUTOR_LOG_*` | Logging configuration (kind, console, file, level, color) |

### 8.2 Manager Environment Variables

| Variable | Description |
|----------|-------------|
| `MANAGER_IP_HOST` | Manager IP address |
| `MANAGER_ADMIN_PORT` | Admin interface port |
| `MANAGER_KEY_SECP256` | Manager's secp256k1 private key for blockchain transactions |
| `MANAGER_DATA_FOLDER` | Path for LevelDB storage (default: `/data`) |
| `MANAGER_REPORTS_FOLDER` | Path for deanonymization reports (default: `/reports`) |
| `MANAGER_ADMIN_COMMUNICATION_PARAMS_REQUEST_TIMEOUT_SEC` | Admin request timeout |
| `MANAGER_COMMUNICATION_PARAMS_REQUEST_TIMEOUT_SEC` | Executor communication timeout (default 30 s); also the execution budget for a whole batch |
| `BLOCKCHAIN_POLLING_INTERVAL` | Seconds between blockchain polls |
| `MAX_BATCH_SIZE` | Max number of requests of one application fetched and processed per poll (default 5, must be > 0) |
| `REORG_TIMEOUT` | Wait time for chain reorganization stabilization |
| `HANDSHAKE_TIMEOUT` | Keyset handshake timeout |
| `CHAIN_RPC_PROTOCOL` | RPC protocol (`http` or `https`) |
| `CHAIN_RPC_ADDRESS` | Chain RPC IP address |
| `CHAIN_RPC_PORT` | Chain RPC port |
| `CHAIN_PROCESSOR_ADDRESS` | ProcessorEndpoint contract address |
| `CHAIN_TEEAUTHENTICATOR_ADDRESS` | TeeAuthenticator contract address |
| `MANAGER_LOG_*` | Logging configuration |
| `LOG_SERVER_*` | Log server configuration (including file rotation) |

### 8.3 Deployer Environment Variables

| Variable | Description |
|----------|-------------|
| `DEPLOYER_PRIVATE_KEY` | Account used for contract deployment |
| `DEPLOYER_ADMIN` | Admin address for contract access control |
| `UPDATE_STATUS_OPERATOR` | Address authorized for state updates (Manager's address) |
| `TEE_NO_ATTESTATION` | `true` for dev mode (skip Nitro attestation) |
| `TEE_SIGNER_ADDRESS` | TEE signing address (derived from Executor signing key) |
| `TEE_PUB_P521` | TEE P-521 public key (derived from Executor communication key) |
| `MIN_FEE_PER_REQUEST` | Minimum fee per request (in Wei) |

