# Vela WASM Host ABI Reference (v0.3.0)

This document is the language-neutral contract between the Executor (the host) and your WASM module (the guest): how the module is instantiated, how bytes are passed in and results come back, how fuel becomes a fee, how a deploy references its artifact, and what to expect about ordering, re-execution and finality. It applies to any language that compiles to WebAssembly — TinyGo, Rust, C, AssemblyScript and so on.

> **Prerequisite**: [1_summary.md §4](1_summary.md#4-wasm-guest-interface) lists the exports with Go examples. This page adds the byte- and field-level details a non-Go guest needs, and the platform rules every guest relies on.

---

## 1. Exports and Module Lifecycle

### 1.1 Exports

The host resolves exports **by name only**; signatures are checked when a call is made, not when the module is loaded. All pointers and lengths are `i32` offsets into the guest's own linear memory.

| Export | Signature | Called for | Required |
|--------|-----------|-----------|----------|
| `memory` | exported linear memory | — | yes |
| `deploy` | `(appId i64, paramsPtr i32, paramsLen i32) -> i32` | `DEPLOYAPP` | yes |
| `deposit` | `(appId i64, senderPtr i32, senderLen i32, tokenPtr i32, tokenLen i32, valuePtr i32, valueLen i32, statePtr i32, stateLen i32) -> i32` | any request with `assetAmount > 0` | yes |
| `process_request` | `(appId i64, senderPtr i32, senderLen i32, requestType i32, payloadPtr i32, payloadLen i32, statePtr i32, stateLen i32) -> i32` | `PROCESS`, `DEANONYMIZATION` | yes |
| `trusted_request` | `(appId i64, payloadPtr i32, payloadLen i32, statePtr i32, stateLen i32) -> i32` | `TRUSTPROCESS` | only for apps with a trigger contract |
| `allocate` | `(size i32) -> i32` | before every non-empty host→guest transfer | yes |
| `deallocate` | `(ptr i32, len i32)` | after the call, to free host-allocated buffers | no — skipped if absent |

Only `deploy`'s signature is exercised at deploy time. A module whose other exports have the wrong signature deploys cleanly and then fails every request that reaches them.

### 1.2 What runs, and when

- **The host never calls `_start` or `_initialize`.** Whatever your toolchain puts in those WASI entry points — runtime setup, static constructors, allocator initialisation, a `main` function — never runs. Build the module so that each export works when called directly on a freshly instantiated module.
- **Only the WASM start section runs**, automatically, when the module is instantiated. If your toolchain emits a start section, it runs before every export call (see the next point) and counts against the execution time limit.
- **Every call runs on a fresh instance.** The host caches the compiled module, not the instance: each `deploy`, `deposit`, `process_request` and `trusted_request` call gets a new instance that is discarded when the call ends. Globals, heap contents and anything else in linear memory do not survive between calls. The application state is passed in every call and returned in every result.
- **Imports are a closed set.** A module may declare only these imports from `wasi_snapshot_preview1`: `args_get`, `args_sizes_get`, `clock_time_get`, `environ_get`, `environ_sizes_get`, `fd_write`, `proc_exit`, `random_get`. The import section is checked after compilation and before instantiation, so a module declaring anything else is refused **before any of its code runs**, start section included. At deploy this is a signed failure (`WASM_INTERNAL`, message starting `failed to load or get module`) and the app is not deployed. Declaring the import is enough to be refused, even if it is never called.
- **Each request is time-limited** by `EXECUTOR_GUEST_EXECUTION_TIMEOUT_MS` (default 10 s). The budget covers every guest call the request makes (`deploy`, or `deposit` plus `process_request`/`trusted_request`), each with its instantiation (including the start section) and the `allocate`/`deallocate` calls around it. A guest that exceeds it is interrupted and the request fails on-chain with `WASM_INTERNAL` and the message `guest execution timed out`.
- **Linear memory is capped** by `EXECUTOR_MAX_GUEST_MEMORY_BYTES` (default and maximum 2 GiB; offsets are exchanged as signed 32-bit values). Exceeding it makes `memory.grow` fail.
- **A trap is not an error result.** A panic, `unreachable`, out-of-bounds access or out-of-memory reaches the host as a trap, and the request fails on-chain. Return the `error` field instead (§3.3).

---

## 2. Passing Bytes In

### 2.1 `allocate`

To hand the guest a byte slice, the host calls `allocate(len)`, expects a **non-zero** offset back, checks that `[ptr, ptr+len)` lies inside memory, and copies the bytes there.

- Returning `0` from `allocate` is how a guest reports that it could not allocate; the request fails.
- **Empty input** is passed as pointer `0`, length `0`, and `allocate` is not called for it.
- **The host owns what it allocated**: after the export returns, it calls `deallocate(ptr, len)` on each input buffer (if `deallocate` is exported). The guest must not free input buffers itself.

### 2.2 Input encoding

Inputs are raw bytes, not JSON (except `constructorParams`, which is the JSON text the deployer supplied).

| Parameter | Encoding |
|-----------|----------|
| `appId` | `i64` application ID |
| `sender` | 20 raw bytes: the request's on-chain sender (the end user, also for facilitator-submitted requests) |
| `token` | 20 raw bytes: the deposited token's address; all zeros = native ETH |
| `value` | Unsigned big-endian integer with no leading zero bytes (1–32 bytes; `deposit` is only called when the amount is non-zero) |
| `requestType` | `i32`: `1` = `PROCESS`, `2` = `DEANONYMIZATION` |
| `payload` | `PROCESS` / `DEANONYMIZATION`: the plaintext the user encrypted, after ECDH decryption. `TRUSTPROCESS`: the bytes the trigger contract returned, unchanged (never encrypted) |
| `state` | Exactly the `state` bytes your previous successful result returned |
| `params` (`deploy`) | The raw JSON value of the deploy descriptor's `constructorParams` field, byte for byte; empty if the field is omitted |

**An empty `payload` never reaches the guest.** The host skips `process_request` and treats the call as a success with no events, the state unchanged and 0 fuel. A `PROCESS` request then succeeds as a no-op; if it carries an asset, `deposit` still runs, so it becomes a deposit-only request. Its fee is the minimum fee, or the `deposit` fuel cost if higher. A `DEANONYMIZATION` request with an empty payload fails (`REQUEST_FUNC_FAILED`), because no report is produced. (`TRUSTPROCESS` payloads are never empty: the `ProcessorEndpoint` enqueues a `TRUSTPROCESS` request only when the trigger returns a non-empty payload.)

---

## 3. Getting Results Out

### 3.1 The length-prefixed result

Every result-returning export returns an `i32` offset. At that offset the host reads a 4-byte **little-endian** `uint32` length, followed by that many bytes of JSON:

```
offset      +0 +1 +2 +3   +4 ...
           [ length (uint32 LE) ][ JSON body, `length` bytes ]
```

- The offset must be non-zero and the whole `[offset, offset+4+length)` window must lie inside memory.
- A length of `0` is an error.
- After copying, the host frees the buffer with `deallocate(offset, 4+length)`.
- If the guest cannot serialise its own result, it may return the reserved body `{"error":"wasm serialization error"}`.

### 3.2 Result JSON

`deploy` returns `{state, fuel, error}`. `deposit` adds `events` and `appEvents`. `process_request` and `trusted_request` add `withdrawals` and `report` as well.

| Field | JSON type | Encoding |
|-------|-----------|----------|
| `state` | string | **base64** of the new state bytes (your own format, typically JSON) |
| `fuel` | string | `"0x"` + hex, e.g. `"0x32"`. **Required, and must be ≥ 0** (see §4.1) |
| `error` | string | Empty or omitted on success; any non-empty value marks the request as failed (§3.3) |
| `events[].userId` | string | `"0x"` + 40 hex digits: the recipient's address |
| `events[].eventSubType` | array | **JSON array of exactly 32 integers (0–255)** — not base64, not hex |
| `events[].data` | string | base64 of the plaintext the Executor encrypts for `userId` |
| `appEvents[].eventSubType` | array | JSON array of exactly 32 integers (0–255) |
| `appEvents[].data` | string | base64 of the plaintext published on-chain as-is |
| `withdrawals[].tokenAddress` | string | `"0x"` + 40 hex digits; all zeros = native ETH |
| `withdrawals[].destinationAddress` | string | `"0x"` + 40 hex digits |
| `withdrawals[].amount` | string | `"0x"` + hex, unsigned |
| `report` | string | base64 of the deanonymization report; set only for `DEANONYMIZATION` requests (required there, refused otherwise) |

The shapes above are exactly what Go's `encoding/json` produces for the `vela-common-go/wasm/types` structs: byte slices become base64 strings, fixed-size byte arrays (`[32]byte`) become arrays of numbers, and `Address` / `Uint256` marshal to `0x` hex strings.

### 3.3 Errors

A non-empty `error` is the guest's normal way to reject a request. The host settles it on-chain as a signed failure, leaves the state unchanged and discards any events, withdrawals and report in that result. It is not a fault.

**The on-chain error message is cut to 100 bytes.** The Executor keeps the first 100 bytes of the message it signs (`RequestCompleted.errorMsg`), and it prefixes your text first:

| Export | Prefix | Bytes left for your `error` |
|--------|--------|----------------------------|
| `deposit` | `failed to process deposit: ` | 73 |
| `process_request` / `trusted_request` | `failed to process request: ` | 73 |
| `deploy` | `failed to load or get module: failed to deploy module: ` | 45 |

The cut counts bytes, not characters, so it can split a multi-byte UTF-8 character. Keep messages short and ASCII, and put the distinguishing part first. Remember that the message is public: never include secret values in it.

---

## 4. Fuel and Fees

### 4.1 Fuel

Every successful result must carry a `fuel` value **≥ 0**. Fuel is **self-reported** by the guest — the host does not meter execution — and it is trusted for the fee computation. Choose values proportional to the work each operation does.

### 4.2 Fee formula

| Outcome | Fee charged | Refund |
|---------|-------------|--------|
| Success (`PROCESS`, `DEANONYMIZATION`, `ASSOCIATEKEY`, `DEPLOYAPP`) | `max(totalFuel × FuelPricePerUnit, MinFeePerRequest)` | `maxFeeValue − fee` |
| Failure (any signed failure) | `minFeePerRequest` (the contract's value) | `maxFeeValue − minFeePerRequest`, plus the full `assetAmount` in its original token |
| `TRUSTPROCESS`, success or failure | `0` | `0` (`maxFeeValue` is `0`) |

- `totalFuel` is the fuel reported by `deploy` for `DEPLOYAPP`; otherwise the sum of the fuel reported by `deposit` (if the request carried an asset) and by `process_request`. `ASSOCIATEKEY` does not call the guest and counts as a fixed 10 fuel.
- `FuelPricePerUnit` and the Executor's `MinFeePerRequest` are **Executor configuration** (`EXECUTOR_FUEL_PRICE_PER_UNIT`, `EXECUTOR_MIN_FEE_PER_REQUEST`), not on-chain values.
- If `maxFeeValue` is lower than the fee, the request fails with `INSUFFICIENT_FUEL` (and is charged the minimum fee like any failure). This is also checked right after `deposit`, before `process_request` runs.
- `TRUSTPROCESS` requests still have to report `fuel`; it is just not charged.
- Fee refunds go to the facilitator for requests submitted through `submitRequestFor`, and to the sender otherwise. All refunds and withdrawals are pull payments, collected with `claim(tokenAddress, payee)`.

### 4.3 `maxFeeValue` and the minimum fee

`maxFeeValue` is the ETH the submitter sets aside for fees. It is sent with the request: `msg.value` must equal `assetAmount + maxFeeValue` for ETH requests, or `maxFeeValue` alone for ERC-20 requests. The contract holds it until the request settles, then splits it exactly into fee + refund.

The contract's `minFeePerRequest` (set at deployment, `MIN_FEE_PER_REQUEST`, readable as `minFeePerRequest()`) is the part of `maxFeeValue` that is always kept:

- Every submission entry point (`submitRequest`, `submitRequestFor`, `submitDeployRequest`, `submitDeployRequestWithTrigger`) reverts with `FeeValueBelowMinimum` if the fee value is below `minFeePerRequest`.
- On success, the contract requires `fee ≥ minFeePerRequest` and `fee + refund == maxFeeValue`.
- On failure, the contract itself charges exactly `minFeePerRequest`, whatever the guest reported.

So a submitter should send at least `minFeePerRequest`, plus enough to cover the expected fuel cost. Whatever is not used comes back as a refund.

> **Operator note:** the Executor's `EXECUTOR_MIN_FEE_PER_REQUEST` must match the contract's `minFeePerRequest`. If the Executor's value is lower, a cheap successful request produces a fee the contract rejects (`InvalidValue`) and the settlement transaction reverts.

---

## 5. Deploying: Artifact Upload and Deploy Descriptor

A deploy has two steps: upload the WASM binary to the Authority Service, then submit the on-chain deploy request that references it by hash. The upload must happen **before** the Manager picks up the deploy request.

### 5.1 Upload

```
POST /deploy/upload          (Authority Service; port 8081 in the local environment)
Content-Type: multipart/form-data, with the module in the form field "wasm"

200 OK
{"artifactId":"sha256:<64 lower-case hex>","wasmSha256":"<64 lower-case hex>"}
```

The service stores the module under its SHA-256. Uploads are limited to 50 MiB by default (`DEPLOY_ARTIFACTS_MAX_SIZE_MB`, `0` = unlimited); a larger body is refused with `413`, and an empty file with `400`.

### 5.2 Deploy descriptor

The `payload` of `submitDeployRequest` / `submitDeployRequestWithTrigger` is a JSON object:

```json
{
  "mode": "artifact_ref",
  "artifactId": "sha256:9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
  "wasmSha256": "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
  "constructorParams": { "anything": "your deploy export expects" }
}
```

| Field | Rule |
|-------|------|
| `mode` | Must be exactly `"artifact_ref"` |
| `wasmSha256` | SHA-256 of the module: exactly 64 **lower-case** hex characters, no `0x` |
| `artifactId` | `"sha256:"` followed by the **same** lower-case hex as `wasmSha256` |
| `constructorParams` | Optional. Any JSON value; passed to `deploy` byte for byte (§2.2) |

The descriptor is decoded strictly: unknown fields, trailing data after the object and upper-case hex are all rejected. Failures are settled on-chain as signed failures:

| Problem | On-chain result |
|---------|-----------------|
| Invalid descriptor | `INTERNAL`, message starting `failed to deploy application` |
| Artifact not uploaded (or not readable) when the deploy is processed | `WASM_INTERNAL`, `wasm module is empty` |
| Module fails to compile, declares a forbidden import, or `deploy` returns an error | `WASM_INTERNAL`, message starting `failed to load or get module` |

A failed deploy also unregisters the trigger passed to `submitDeployRequestWithTrigger`, so the trigger address can be reused.

### 5.3 `protocolVersion`

Every submission entry point (`submitRequest`, `submitRequestFor`, `submitDeployRequest`, `submitDeployRequestWithTrigger`) takes a `uint8 protocolVersion`. It versions the request format shared by clients, the contract and the enclave, and changes only when that format changes.

The current value is **`0`** (`ProcessorEndpoint.PROTOCOL_VERSION()`, exported by the TypeScript client as `PROTOCOL_VERSION`). It is the only value accepted: the contract reverts any other value with `InvalidProtocolVersion`, and the Executor refuses to process it. It is also the EIP-712 domain `version` (`"0"`) used by `submitRequestFor` signatures.

---

## 6. Trusted Requests and Triggers

### 6.1 Sender and authentication of `trusted_request`

A `TRUSTPROCESS` request cannot be submitted by anyone: `submitRequest` rejects it with `InvalidRequestType`. The `ProcessorEndpoint` creates one only inside `stateUpdate`, when the application's registered trigger contract returns a non-empty payload from `getTrustProcessPayload`. The queued request has:

| Field | Value |
|-------|-------|
| `sender` | the trigger contract's address |
| `facilitator` | `address(0)` |
| `tokenAddress`, `assetAmount`, `maxFeeValue` | `0` — no deposit and no fee |
| `payload` | the bytes the trigger returned, in clear text |

What this means for the guest:

- `trusted_request` receives **no sender**. There is no end user behind the request, and nothing in it is signed by one. Recipients of any events it emits must come from your state.
- The payload's only guarantee is its origin: **it was produced by this application's own trigger contract**. Its content is whatever that contract computed (typically from the `AppEvent`s your app emitted and the result of the trigger's on-chain action). Validate it like any other input, and tie it to something your state already expects (e.g. a pending lock ID), resolving each one exactly once.
- The payload is public on-chain and not encrypted. Do not expect secrets in it.

### 6.2 Triggers are not called for failed requests

The trigger runs only when a request **succeeds**. When a request settles as failed, the contract refunds and returns before reaching the trigger: there is no claim to the trigger, no `execute`, no `withdraw`, no `getTrustProcessPayload`, no `TriggerExecuted` / `TriggerWithdraw` event and no new `TRUSTPROCESS` request. In particular, a failed `trusted_request` ends a chain of trigger round-trips.

---

## 7. Ordering, Re-execution and Finality

### 7.1 Ordering

Requests are not processed in global submission order. Each application has its own queue; the `TRUSTPROCESS` queue is served first, then deploys, then applications take turns. Within one application, requests are processed in submission order. See [1_summary.md §2.1](1_summary.md#processorendpoint).

### 7.2 A request can run more than once

The guest may be invoked several times for the same request. **Only the run whose result settles on-chain counts.** A request is re-run when:

- the settlement transaction fails: the Manager rolls its local state back and processes the request again on the next poll;
- a chain reorganization removes the settlement: the Manager waits up to `REORG_TIMEOUT` (default 180 s), rolls its local state back to the root now on-chain, and processes the request again;
- the batch runs out of time, or the Executor shuts down, while the request is executing: it is abandoned without being signed and stays pending;
- a request in the same batch hits a hard failure (one that cannot be signed): it and the requests after it stay pending.

Consequences for guest code:

- Being invoked does not mean the result will be used. Never assume a side effect happened because your export ran; the only effects are the ones in a settled result.
- A re-run starts from the same state but can give a different result if the code reads the clock (`clock_time_get`) or randomness (`random_get`). Keep results a function of the inputs.

### 7.3 Reorganizations and finality

The Manager does not wait for confirmations: it reads pending requests and state roots at the latest block, and treats its own transactions as done once they are included in a block. A chain reorganization can therefore remove a settlement that has already been observed — including its `RequestCompleted`, `UserEvent`, `AppEvent`, `Refund` and `Withdrawal` events and any credited claim. The request is then executed again (§7.2), possibly with a different outcome, for example if other requests now settle before it.

**Recommendation:** clients and indexers should treat a request's result — events, refunds, withdrawal credits — as final only once the block containing its settlement is final on the chain. Show results earlier as pending if you want a responsive UI, but do not take irreversible off-chain actions on them before finality.
