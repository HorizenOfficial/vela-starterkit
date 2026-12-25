# Vela TypeScript Client Library

The `@horizen/vela-common-ts` library provides everything a browser application needs to interact with the Vela CCE platform: key derivation from a wallet, payload encryption, request submission, event decryption, and withdrawal collection. It is designed for browser environments using the Web Crypto API.

> **Prerequisite**: Read `1_summary.md` for the full system architecture. This document focuses on the client side — how a user's browser application communicates with the platform.

Source code: https://github.com/HorizenOfficial/vela-common-ts

---

## Installation

```bash
npm install @horizen/vela-common-ts@0.2.0 ethers@6
```

The browser examples use the npm package `@horizen/vela-common-ts` at 0.2.0 and its peer dependency `ethers` v6. The Vela contracts have their own version number (v0.3.0 in this guide).

Use TypeScript 5.7 or later to type-check the SDK declarations. They use generic typed arrays such as `Uint8Array<ArrayBuffer>`. For a browser app built with a bundler, merge these options into `tsconfig.json`.

```json
{
  "compilerOptions": {
    "target": "ES2022",
    "module": "ESNext",
    "moduleResolution": "bundler",
    "customConditions": ["browser"]
  }
}
```

The SDK exports `ethersSignerFromBrowser` through its `browser` entry point. Without that condition, TypeScript can select the Node declarations and report TS2305. Make sure your bundler also uses the `browser` condition when building for the web.

Vela is deployed on Base (Base Sepolia for testing). The chain must support the Cancun hard fork or later.

---

## Quick Overview

A typical user interaction follows this flow:

```
1. Connect wallet           →  ethersSignerFromBrowser()
2. Initialize client        →  new VelaClient(signer, ...)
3. Register encryption key  →  submitRequest(ASSOCIATEKEY, ...) → wait for RequestCompleted
4. Encrypt & send request   →  encryptForTee(payload) → submitRequest(PROCESS, ...)
5. Wait for completion      →  getRequestCompletedEvent(requestId, ...)
6. Decrypt response events  →  getCurrentUserEvents(...) or fetchAndDecryptUserEvents(...)
7. Collect withdrawals      →  getPendingClaims(token, addr) → claim(token, addr)
```

Deployers additionally use `submitDeployRequest*` / `getDeployRequestCompletedEvent` — see the [Deploying a WASM Application](#deploying-a-wasm-application) section.

---

## Connecting a Wallet

```typescript
import { ethersSignerFromBrowser } from "@horizen/vela-common-ts";

// Get signer from MetaMask (or any injected wallet)
const signer = await ethersSignerFromBrowser();
```

This uses `window.ethereum` to create an ethers.js `BrowserProvider` and returns a `Signer`. Works with MetaMask, WalletConnect, and other injected providers.

---

## Initializing the Client

```typescript
import { VelaClient } from "@horizen/vela-common-ts";

const client = new VelaClient(
  signer,
  false,                          // useAlternativeSign (true for eth_sign RPC)
  "0x<TeeAuthenticator address>", // TEE Authenticator contract (proxy)
  "0x<ProcessorEndpoint address>"  // Processor Endpoint contract (proxy)
);
```

`ProcessorEndpoint`, `TeeAuthenticator` and `AuthorityRegistry` run behind UUPS proxies: always pass the **proxy** addresses, not the implementation addresses. They stay the same across contract upgrades.

The client wraps both smart contracts and handles key derivation, encryption, and decryption internally.

| Parameter | Description |
|-----------|-------------|
| `signer` | ethers.js Signer from the user's wallet |
| `useAlternativeSign` | Use `eth_sign` RPC method instead of `signMessage()`. Set `true` if the wallet doesn't support EIP-191 personal_sign |
| `teeAuthenticatorAddress` | On-chain (proxy) address of the TEE Authenticator contract |
| `processorEndpointAddress` | On-chain (proxy) address of the Processor Endpoint contract |

---

## Key Derivation

Every user needs a P-521 key pair for encrypted communication with the TEE. The library derives this deterministically from the user's wallet signature — the same wallet always produces the same key pair, with no extra seed phrase to manage.

```typescript
// Automatic — the client derives keys internally when needed
const keyPair = await client.getSignerKeyPair();
// keyPair.privateKey  → CryptoKey (for decrypting events)
// keyPair.publicKey   → CryptoKey (registered on-chain for receiving events)
```

### How It Works

1. The library asks the wallet to sign a challenge message
2. The signature bytes become the Input Keying Material (IKM) for HKDF
3. HKDF derives a P-521 private key using rejection sampling
4. The public key is computed from the private key

```
wallet.signMessage("horizen0x1234...")
       │
       ▼ signature bytes (IKM)
    HKDF-SHA256(ikm, salt=[], info=[])
       │
       ▼ 528-bit output (MSB masked to 521 bits)
    rejection sampling → valid P-521 private key
       │
       ▼
    P521KeyPair { privateKey, publicKey }
```

Since the derivation is deterministic, the user doesn't need to store or back up the key — it can always be re-derived from the same wallet.

### Low-Level Key Functions

For advanced use cases, the library also exports lower-level key operations:

```typescript
import {
  deriveP521PrivateKeyFromSigner,  // derive from any ethers Signer
  deriveKeyPairFromHKDF,            // derive from raw IKM bytes
  deriveKeyPairFromSeed,            // derive from a seed (uses SHA-512)
  generateKeyPair,                  // generate a random P-521 key pair
  importPublicKeyFromHex,           // import a public key from hex
  exportPublicKeyToHex,             // export a public key to hex
  importPrivateKeyFromHex,          // import a private key from hex (d value)
  importPrivateKeyFromJWK,          // import a private key from JWK
  exportPrivateKeyToJWK,            // export a private key to JWK
  P521KeyPair,
} from "@horizen/vela-common-ts";

// Derive with custom challenge/salt/info
const keyPair = await deriveP521PrivateKeyFromSigner(
  signer,
  false,
  "custom-challenge",     // override default "horizen"
  new Uint8Array([1, 2]), // custom HKDF salt
  new Uint8Array([3, 4])  // custom HKDF info
);

// Import a public key received from elsewhere
const teePubKey = await importPublicKeyFromHex("04abcdef...");

// Export for display or storage
const hexPubKey = await exportPublicKeyToHex(keyPair.publicKey);

// Import/export private keys
const privKey = await importPrivateKeyFromHex("abcdef...");
const jwk = await exportPrivateKeyToJWK(keyPair.privateKey);
```

---

## Registering Your Key (Associate Key)

Before you can receive encrypted events or submit encrypted payloads, register your P-521 public key with an `ASSOCIATEKEY` request. The transaction receipt confirms submission. Use [`waitForSuccess`](#waiting-for-completion) from the [payments module](#deposit-funding-your-account) to check that registration succeeded before using the key.

The `ASSOCIATEKEY` payload is either:
- **133 bytes** — raw uncompressed P-521 public key only, or
- **226 bytes** — public key (133 B) concatenated with an encrypted subtype seed (93 B). Opt in to this form if you want privacy-preserving event sub-types derived from the seed via HMAC (see `generateSubtypeSet`).

```typescript
import {
  RequestType,
  exportPublicKeyToHex,
  hexToBytes,
  ETH_TOKEN,
  PROTOCOL_VERSION,
  // For option B, also import these helpers.
  // buildAssociateKeyPayload, generateSeed, encryptSeed, importPublicKeyFromHex,
} from "@horizen/vela-common-ts";
import { waitForSuccess } from "./payments.js";

const keyPair = await client.getSignerKeyPair();
const publicKeyHex = await exportPublicKeyToHex(keyPair.publicKey);

// Option A: 133-byte payload (public key only)
const publicKeyBytes = hexToBytes(publicKeyHex);

// Option B: 226-byte payload (public key + encrypted subtype seed)
// const seed = generateSeed(secp256k1PrivateKey);          // raw 32-byte secp256k1 key → 65-byte seed
// const teePubKey = await importPublicKeyFromHex(await client.getTeePublicKey());
// const encryptedSeed = await encryptSeed(seed, keyPair.privateKey, teePubKey); // 93-byte envelope
// const publicKeyBytes = await buildAssociateKeyPayload(keyPair.publicKey, encryptedSeed);

const receipt = await client.submitRequestAndWaitForRequestId(
  PROTOCOL_VERSION,          // protocol version
  applicationId,             // your application ID
  RequestType.ASSOCIATEKEY,  // request type
  publicKeyBytes,            // payload = public key (+ optional encrypted seed)
  ETH_TOKEN,                 // token address (0x0 for ETH)
  0n,                        // asset amount (no deposit for ASSOCIATEKEY)
  maxFee                     // max fee in wei
);

await waitForSuccess(client, receipt);
console.log("Key registered, requestId:", receipt.requestId);
```

The Executor stores your public key (and optional subtype seed) in the application's user key store. All future events targeted at your address will be encrypted with this key.

---

## Submitting Requests

The [Nova payment app](./2_private-transfer-app.md) uses `PROCESS` for two different operations. A deposit moves a public asset into the app. A private transfer spends a balance already in the app. The outer `tokenAddress` and `assetAmount` describe the **deposit**. They do not select the asset to transfer between users.

### Deposit (Funding Your Account)

Save the deposit, private transfer, [completion helper and payment example](#waiting-for-completion) together in `payments.ts`. They use the API shared by the [npm package at 0.2.0](https://www.npmjs.com/package/@horizen/vela-common-ts/v/0.2.0) and the [v0.3.0 source](https://github.com/HorizenOfficial/vela-common-ts/blob/v0.3.0/src/blockchain/client.ts). Amounts are in the asset's smallest units. The fee budget is always in wei. Check that `applicationId` fits in `uint64` and that `amount` and `maxFee` each fit in `uint256` before approving tokens or encrypting a transfer.

For a deposit alone, send an empty payload. The app credits the sender without executing a transfer. For ERC-20 deposits, both the platform and the app must allow the token. This example assumes a fresh allowance and approves exactly the deposit amount.

```typescript
import {
  ETH_TOKEN, PROTOCOL_VERSION, RequestType, stringToBytes, type VelaClient,
} from "@horizen/vela-common-ts";
import { Contract, isAddress, isError, isHexString, parseUnits, toQuantity } from "ethers";

type Transaction = Awaited<ReturnType<VelaClient["submitRequest"]>>;
type Submission = Awaited<ReturnType<VelaClient["submitRequestAndWaitForRequestId"]>>;
type PaymentStage = "deposit" | "transfer";

export class ReceiptInterrupted<T> extends Error {
  constructor(
    readonly stage: "approval" | PaymentStage,
    readonly hash: string,
    cause: unknown,
    readonly resume: () => Promise<T>,
  ) {
    super(`Could not confirm ${stage} transaction ${hash}`, { cause });
  }
}

async function mined(
  tx: Transaction, stage: "approval" | PaymentStage, resume: () => Promise<Submission>,
) {
  let receipt;
  try {
    receipt = await tx.wait();
  } catch (cause) {
    if (isError(cause, "CALL_EXCEPTION") || isError(cause, "TRANSACTION_REPLACED")) throw cause;
    throw new ReceiptInterrupted(stage, tx.hash, cause, resume);
  }
  if (!receipt) throw new ReceiptInterrupted(stage, tx.hash, new Error("No receipt yet"), resume);
  if (receipt.hash !== tx.hash || receipt.status !== 1) {
    throw new Error(`Expected a successful receipt for ${tx.hash}`);
  }
  return receipt;
}

async function submitted(
  tx: Transaction, stage: PaymentStage, applicationId: bigint,
): Promise<Submission> {
  const receipt = await mined(tx, stage, () => submitted(tx, stage, applicationId));
  const ids = receipt.logs.flatMap(log =>
    log.address === tx.to && "eventName" in log && log.eventName === "RequestSubmitted" &&
    log.args.applicationId === applicationId && log.args.sender === tx.from
      ? [log.args.requestId] : [],
  );
  if (ids.length !== 1 || !isHexString(ids[0], 32)) {
    throw new Error(`Expected one matching RequestSubmitted in ${tx.hash}`);
  }
  return { requestId: ids[0], transactionReceipt: receipt };
}

function requireUint(value: bigint, bits: 64 | 256, label: string) {
  if (typeof value !== "bigint" || value < 0n || value >= (1n << BigInt(bits))) {
    throw new RangeError(`${label} must fit in uint${bits}`);
  }
}

function requireRequestFields(applicationId: bigint, maxFee: bigint) {
  requireUint(applicationId, 64, "applicationId");
  requireUint(maxFee, 256, "maxFee");
}

function requireNonzeroAddress(value: string, label: string) {
  if (!isHexString(value, 20) || !isAddress(value) || value === ETH_TOKEN) {
    throw new Error(`Expected a nonzero hex address for ${label}`);
  }
}

export async function deposit(
  client: VelaClient, applicationId: bigint, tokenAddress: string,
  amount: bigint, maxFee: bigint,
) {
  requireRequestFields(applicationId, maxFee);
  requireUint(amount, 256, "amount");
  if (tokenAddress === ETH_TOKEN) requireUint(amount + maxFee, 256, "amount + maxFee");

  async function submit() {
    const tx = await client.submitRequest(
      PROTOCOL_VERSION, applicationId, RequestType.PROCESS,
      new Uint8Array(0), tokenAddress, amount, maxFee,
    );
    return submitted(tx, "deposit", applicationId);
  }
  if (tokenAddress === ETH_TOKEN) return submit();
  requireNonzeroAddress(tokenAddress, "token");
  if (amount === 0n) throw new RangeError("ERC-20 deposit amount must be positive");

  const approval = await client.approveToken(tokenAddress, amount);
  const token = new Contract(tokenAddress, [
    "function approve(address spender, uint256 amount) returns (bool)",
    "function allowance(address owner, address spender) view returns (uint256)",
  ], approval.provider);
  const [spender] = token.interface.decodeFunctionData("approve", approval.data);
  let funding: Promise<Submission> | undefined;

  function afterApproval(): Promise<Submission> {
    // Share the receipt and allowance checks before either caller can spend the allowance.
    return funding ??= checkApproval().catch(error => {
      if (error instanceof ReceiptInterrupted) funding = undefined;
      throw error;
    }).then(submit);
  }

  async function checkApproval() {
    await mined(approval, "approval", afterApproval);
    let allowance: bigint;
    try {
      allowance = await token.allowance(approval.from, spender);
    } catch (cause) {
      throw new ReceiptInterrupted("approval", approval.hash, cause, afterApproval);
    }
    if (allowance < amount) throw new Error(`Insufficient allowance after ${approval.hash}`);
  }
  return afterApproval();
}
```

Use `submitRequest` to keep the transaction hash while waiting for a receipt. The ethers contract decodes the receipt logs. Match the processor, application and sender before reading the request ID. If you call `deposit` or `privateTransfer` directly, resuming a `ReceiptInterrupted` returns the submission. The [payment example](#waiting-for-completion) also waits for app completion.

For ETH deposits the SDK sends `amount + maxFee` as the transaction value, so the sum must also fit in `uint256`. For ERC-20 it sends only `maxFee` in ETH and the processor pulls the approved tokens with `transferFrom`. The processor rejects zero ERC-20 deposits, so check that the amount is positive before calling `approveToken`.

### Encrypt and Submit

Wait for the deposit to [complete successfully](#waiting-for-completion) before spending it. If the sender already has enough private funds, skip the deposit. Both users must have registered their keys in this app.

Put the asset address and amount **inside** the transfer instruction. `toQuantity` converts the bigint into a hexadecimal string for Nova's JSON format. Pass `ETH_TOKEN` and `0n` outside the encrypted payload for both ETH and ERC-20 transfers. Only the fee budget is sent, and no new token approval is needed. Nova accepts up to 100 UTF-8 bytes for `invoice_id`. Check its encoded size before encrypting.

```typescript
async function prepareTransfer(
  client: VelaClient, recipient: string, tokenAddress: string, amount: bigint, invoiceId?: string,
) {
  requireNonzeroAddress(recipient, "recipient");
  if (tokenAddress !== ETH_TOKEN) requireNonzeroAddress(tokenAddress, "token");
  requireUint(amount, 256, "amount");
  if (invoiceId !== undefined && stringToBytes(invoiceId).length > 100) {
    throw new Error("invoice_id exceeds 100 UTF-8 bytes");
  }
  const payload = JSON.stringify({
    type: "transfer",
    transfer: {
      to: recipient,
      tokenAddress,
      amount: toQuantity(amount),
      invoice_id: invoiceId,
    },
  });
  return client.encryptForTee(stringToBytes(payload));
}

async function submitTransfer(
  client: VelaClient, applicationId: bigint, encrypted: Uint8Array, maxFee: bigint,
) {
  const tx = await client.submitRequest(
    PROTOCOL_VERSION, applicationId, RequestType.PROCESS,
    encrypted, ETH_TOKEN, 0n, maxFee,
  );
  return submitted(tx, "transfer", applicationId);
}

export async function privateTransfer(
  client: VelaClient, applicationId: bigint, recipient: string,
  tokenAddress: string, amount: bigint, maxFee: bigint, invoiceId?: string,
) {
  requireRequestFields(applicationId, maxFee);
  const encrypted = await prepareTransfer(client, recipient, tokenAddress, amount, invoiceId);
  return submitTransfer(client, applicationId, encrypted, maxFee);
}
```

`encryptForTee()` handles the full encryption flow internally:
1. Fetches the TEE's P-521 public key from the `TeeAuthenticator` contract
2. Derives the user's P-521 private key from the wallet
3. Performs ECDH to compute a shared secret
4. Derives an AES-256 key via HKDF
5. Encrypts the payload with AES-256-GCM

### Request Types

The following values are defined by the contracts. The SDK at 0.2.0 exposes the first four values. The v0.3.0 tag also includes `TRUSTPROCESS`.

```text
enum RequestType {
  DEPLOYAPP = 0,       // deploy a new WASM application
  PROCESS = 1,         // standard request (transfer, withdraw, etc.)
  DEANONYMIZATION = 2, // request a deanonymization report
  ASSOCIATEKEY = 3,    // register a P-521 public key
  TRUSTPROCESS = 4     // created on-chain by an app's trigger contract
}
```

`TRUSTPROCESS` requests show up in `RequestSubmitted` events but cannot be submitted directly: `submitRequest` reverts with `InvalidRequestType`, as it does for `DEPLOYAPP`.

---

## Waiting for Completion

A request ID confirms submission. Wait for status `0n` on the matching `RequestCompleted` event before using a registered key or spending a deposit. For deployments, pass `"deploy"` to check `DeployRequestCompleted` instead. Filter by `receipt.requestId` and leave the application ID filter unset. Use `result.applicationId` only after the matching completion reports status `0n`.

Both SDK methods take the **upper** block bound first (`undefined` for the latest block) and the **lower** bound second (the submission block). The helper makes up to 60 checks, two seconds apart. If polling times out or the event lookup throws, keep the receipt. Check the cause of any lookup error before calling the helper again with the same arguments. This resumes polling without submitting a second transaction.

```typescript
export class ConfirmationInterrupted extends Error {
  constructor(readonly receipt: Submission, cause: unknown) {
    super(`Could not check request ${receipt.requestId}`, { cause });
  }
}

export class ConfirmationTimeout extends Error {
  constructor(readonly receipt: Submission) {
    super(`Still waiting for request ${receipt.requestId}`);
  }
}

export async function waitForSuccess(
  client: VelaClient,
  receipt: Submission,
  kind: "request" | "deploy" = "request",
) {
  const { requestId, transactionReceipt: { blockNumber } } = receipt;
  for (let attempt = 0; attempt < 60; attempt++) {
    if (attempt > 0) {
      await new Promise(resolve => setTimeout(resolve, 2000));
    }
    let result;
    try {
      result = kind === "deploy"
        ? await client.getDeployRequestCompletedEvent(undefined, requestId, undefined, blockNumber)
        : await client.getRequestCompletedEvent(requestId, undefined, blockNumber);
    } catch (cause) {
      throw new ConfirmationInterrupted(receipt, cause);
    }
    if (result) {
      if (result.status !== 0n) {
        throw new Error(`Request ${requestId} failed (${result.errorCode}): ${result.errorMessage}`);
      }
      return result;
    }
  }
  throw new ConfirmationTimeout(receipt);
}
```

For example, deposit 1.234567 USDC and pay 0.654321 USDC using a six-decimal test token. Verify the token contract and the registered recipient on your chain first. The example checks both address formats and rejects the zero address before approving tokens. With initially empty accounts, the sender ends up with 0.580246 private USDC and the recipient with 0.654321.

```typescript
type ResumePayment = () => ReturnType<typeof waitForSuccess>;

export class PaymentInterrupted extends ConfirmationInterrupted {
  constructor(
    error: ConfirmationInterrupted,
    readonly stage: PaymentStage,
    readonly resume: ResumePayment,
  ) {
    super(error.receipt, error.cause);
  }
}

export class PaymentTimeout extends ConfirmationTimeout {
  constructor(
    receipt: Submission,
    readonly stage: PaymentStage,
    readonly resume: ResumePayment,
  ) {
    super(receipt);
  }
}

export class TransferPreparationInterrupted extends Error {
  readonly stage = "transfer";
  constructor(
    readonly receipt: Submission,
    cause: unknown,
    readonly resume: ResumePayment,
  ) {
    super(`Could not prepare transfer after deposit ${receipt.requestId}`, { cause });
  }
}

export async function payWithTestUsdc(
  client: VelaClient, applicationId: bigint, recipient: string,
  usdcAddress: string, maxFee: bigint,
) {
  requireNonzeroAddress(usdcAddress, "USDC");
  requireNonzeroAddress(recipient, "recipient");
  let payment: ReturnType<ResumePayment> | undefined;

  function startTransfer(receipt: Submission): ReturnType<ResumePayment> {
    // Only preparation is safe to retry. Keep the shared promise once submission starts.
    return payment ??= prepareTransfer(
      client, recipient, usdcAddress, parseUnits("0.654321", 6), "INV-2025-001",
    ).catch(cause => {
      payment = undefined;
      throw new TransferPreparationInterrupted(receipt, cause, () => startTransfer(receipt));
    }).then(encrypted => track("transfer", submitTransfer(client, applicationId, encrypted, maxFee)));
  }

  async function track(stage: PaymentStage, pending: Promise<Submission>): ReturnType<ResumePayment> {
    let receipt: Submission;
    try {
      receipt = await pending;
    } catch (error) {
      if (!(error instanceof ReceiptInterrupted)) throw error;
      throw new ReceiptInterrupted(error.stage, error.hash, error.cause,
        () => track(stage, error.resume()));
    }
    return confirm(stage, receipt);
  }

  async function confirm(stage: PaymentStage, receipt: Submission): ReturnType<ResumePayment> {
    const resume = () => confirm(stage, receipt);
    let result;
    try {
      result = await waitForSuccess(client, receipt);
    } catch (error) {
      if (error instanceof ConfirmationTimeout) {
        throw new PaymentTimeout(receipt, stage, resume);
      }
      if (error instanceof ConfirmationInterrupted) {
        throw new PaymentInterrupted(error, stage, resume);
      }
      throw error;
    }
    if (stage === "transfer") return result;
    return startTransfer(receipt);
  }

  return track("deposit", deposit(
    client, applicationId, usdcAddress, parseUnits("1.234567", 6), maxFee,
  ));
}
```

Calling `payWithTestUsdc` again starts a new payment. Keep the most recent error and use its `resume()` function to continue the original payment.

- `ReceiptInterrupted` retains the stage and transaction hash. It can occur while waiting for the approval, deposit or transfer receipt or reading the allowance. Resume waits for the same transaction. After approval, the example checks the current allowance before depositing.
- `TransferPreparationInterrupted` retains the confirmed deposit receipt. For example, reading the TEE public key can fail before the transfer is sent. Once connectivity returns, resume prepares the transfer again and submits it once. It skips approval and deposit.
- `PaymentTimeout` means the polling window ended without a matching completion event.
- `PaymentInterrupted` means the event lookup threw an error. Both completion errors retain the stage and request receipt. Once a transfer has been submitted, resuming its confirmation only checks the original request.

Inspect the cause before resuming. Reconnect to the same chain and account first. A reverted or replaced transaction, a missing or ambiguous request ID, or a confirmed rejection requires separate handling. If the send itself fails before returning a hash, reconcile the wallet history before making another payment.

This caller allows one more polling window after a timeout. It passes interrupted lookups and transfer preparation failures back to the UI.

```typescript
import {
  payWithTestUsdc, PaymentTimeout, PaymentInterrupted, ReceiptInterrupted, TransferPreparationInterrupted,
} from "./payments.js";

const result = await payWithTestUsdc(
  client, applicationId, recipient, usdcAddress, maxFee,
).catch((error: unknown) => {
  if (error instanceof ReceiptInterrupted) {
    console.error("Check transaction", error.stage, error.hash, error.cause);
    throw error;
  }
  if (error instanceof TransferPreparationInterrupted) {
    console.error("Transfer not sent after deposit", error.receipt.requestId, error.cause);
    throw error;
  }
  if (error instanceof PaymentInterrupted) {
    console.error("Confirmation interrupted", error.stage, error.receipt.requestId, error.cause);
    throw error;
  }
  if (!(error instanceof PaymentTimeout)) throw error;
  console.log("Pending", error.stage, error.receipt.requestId);
  return error.resume();
});
console.log("Payment confirmed", result.requestId);
```

This example keeps the continuation in memory. It does not survive a page reload. After a reload, check the original requests before starting another payment.

For ETH, pass `ETH_TOKEN` to both functions and use `parseEther` from ethers, for example `parseEther("1")` for the deposit and `parseEther("0.6")` for the payment.

Several requests of the same application can be settled in a single transaction (batch execution). Each request still gets its own `RequestCompleted`, `UserEvent`, `AppEvent`, `Refund` and `Withdrawal` events, so lookups by `requestId` work as usual — but do not assume one completed request per transaction or per block. Trigger requests, deploys and requests of apps with a trigger contract are always settled one per transaction.

Requests are also not processed in global submission order: each application has its own queue, trigger requests are served first, then deploys, then applications take turns. Within one application, requests are processed in submission order.

### Error Codes

The browser SDK at 0.2.0 does not export `ErrorCode`. Define the enum below locally to match the contract's `Structs.ErrorCode`. When present, `RequestResult.errorCode` is a `bigint` and the subgraph's `errorCode` is a `number`. For example, compare `Number(result.errorCode) === ErrorCode.WRONG_KEY_SENT`.

```typescript
enum ErrorCode {
  NO_ERROR = 0,
  UNKNOWN = 1,
  INTERNAL = 2,
  APPLICATION_ALREADY_DEPLOYED = 3,
  FUNCTION_NOT_FOUND = 4,
  DEPOSIT_FAILED = 5,
  REQUEST_FUNC_FAILED = 6,
  WRONG_KEY_SENT = 7,
  PUB_KEY_NOT_REGISTERED = 8,
  NO_REPORT_DATA_FOUND = 9,
  WASM_INTERNAL = 10,
  INSUFFICIENT_FUEL = 11
}
```

`APP_NOT_DEPLOYED` no longer exists, so every code from `WRONG_KEY_SENT` onward is one lower than in Vela v0.2.0. An oversized application state is reported as `REQUEST_FUNC_FAILED` and a guest execution timeout as `WASM_INTERNAL`; `errorMessage` gives the detail (e.g. `guest execution timed out`).

---

## Decrypting Events

Each `UserEvent` is encrypted for its recipient. In [Nova](./2_private-transfer-app.md), the event type (for example, `deposit` or `transfer_received`) is inside the encrypted JSON. The indexed `eventSubType` is a separate `bytes32` value. It is zero for a user who registered only a public key. If the user also registered a subtype seed, the Executor derives an opaque value from it.

The following examples query one completed request and filter by `type` after decryption. Set `depositRequestId` to the `requestId` returned by `deposit` and `transferRequestId` to the one returned by `privateTransfer`. Both examples work with either registration method.

### Option A: Direct Contract Query

```typescript
import { bytesToString } from "@horizen/vela-common-ts";

const events = await client.getCurrentUserEvents(
  currentBlock,                        // fromBlock (upper bound)
  deployBlock,                         // toBlock (lower bound)
  applicationId,
  depositRequestId,                    // use the depositor's client
  undefined,                           // any eventSubType
  data => JSON.parse(bytesToString(data)).type === "deposit",
  false                                // stopAtFirst
);

for (const eventBytes of events) {
  const event = JSON.parse(bytesToString(eventBytes));
  console.log(event);
  // { type: "deposit", amount: "0x...", balance: "0x...", nonce: 1 }
}
```

The client internally:
1. Queries `UserEvent` logs from the `ProcessorEndpoint` contract
2. Attempts to decrypt each event with the user's private key
3. Silently skips events intended for other users (decryption fails)
4. Applies the filter function on successfully decrypted payloads

### Option B: Subgraph Query (Recommended for Production)

Use the recipient's client and the transfer request ID. The subgraph helper accepts an empty array to omit the subtype filter. It applies the result limit after decryption and filtering.

```typescript
import {
  createSubgraphClient,
  fetchAndDecryptUserEvents,
  importPublicKeyFromHex,
  bytesToString,
} from "@horizen/vela-common-ts";

// Create subgraph client
const subgraph = createSubgraphClient(
  "https://your-subgraph-endpoint/graphql",
  10_000  // timeout in ms
);

// Health check
await subgraph.healthCheck();

// Fetch TEE public key (needed for decryption)
const teePublicKeyHex = await client.getTeePublicKey();
const teePublicKey = await importPublicKeyFromHex(teePublicKeyHex);

// Get user's private key
const keyPair = await client.getSignerKeyPair();

const events = await fetchAndDecryptUserEvents(
  subgraph,
  teePublicKey,
  keyPair.privateKey,
  applicationId,
  transferRequestId,
  [],     // any eventSubType
  10,     // limit (0 = no limit)
  data => JSON.parse(bytesToString(data)).type === "transfer_received"
);

for (const eventBytes of events) {
  const event = JSON.parse(bytesToString(eventBytes));
  console.log(event);
}
```

`fetchAndDecryptUserEvents` handles pagination automatically — it fetches pages of events from the subgraph (up to 1000 per page), attempts decryption on each, and accumulates results until the limit is reached.

### Subgraph Types

```typescript
interface UserEvent {
  applicationId: bigint;
  requestId: string;
  eventSubType: string;
  encryptedData: Uint8Array;   // raw encrypted bytes
  blockNumber: number;
  logIndex: number;
  sortKey: bigint;             // for pagination cursor
}

interface AppEvent {                // plaintext app-level event
  applicationId: bigint;
  requestId: string;
  eventSubType: string;
  data: Uint8Array;
  blockNumber: number;
  logIndex: number;
  sortKey: bigint;
}

interface RequestCompleted {
  applicationId: bigint;
  requestId: string;
  status: number;
  errorCode: number;
  errorMessage: string;
  applicationFees: bigint;
  blockNumber: number;
}

interface DeployRequestCompleted {  // emitted for submitDeployRequest completions
  applicationId: bigint;
  requestId: string;
  applicationFees: bigint;
  status: number;
  errorCode: number;
  errorMessage: string;
  blockNumber: number;
}

interface OnChainRefund {
  applicationId: bigint;
  requestId: string;
  to: string;
  tokenAddress: string;           // 0x0 = ETH
  amount: bigint;
  blockNumber: number;
}

interface OnChainWithdrawal {
  applicationId: bigint;
  requestId: string;
  to: string;
  tokenAddress: string;           // 0x0 = ETH
  amount: bigint;
  blockNumber: number;
}

interface ClaimExecuted {           // emitted when a pending claim is pulled
  tokenAddress: string;
  payee: string;
  amount: bigint;
  blockNumber: number;
}
```

---

## Deploying a WASM Application

Deploys go through a dedicated endpoint (`submitDeployRequest`) — not `submitRequest`. The caller must hold `DEPLOYER_ROLE` on the `ProcessorEndpoint` contract. The payload is a JSON deploy descriptor that references the WASM artifact by its `sha256` (the artifact itself is uploaded out-of-band to the Authority Service beforehand):

```typescript
import { PROTOCOL_VERSION } from "@horizen/vela-common-ts";
import { waitForSuccess } from "./payments.js";

const response = await fetch("/payment_app.wasm");
if (!response.ok) throw new Error(`WASM download failed (HTTP ${response.status})`);
const wasmBytes = await response.arrayBuffer();
if (!wasmBytes.byteLength || !WebAssembly.validate(wasmBytes)) {
  throw new Error("Expected a valid WASM module");
}
const wasmSha256 = new Uint8Array(
  await crypto.subtle.digest("SHA-256", wasmBytes)
);

const receipt = await client.submitDeployRequestAndWaitForRequestId(
  PROTOCOL_VERSION,
  maxFee,
  wasmSha256,
  { /* optional constructor params, included in the deploy descriptor */ },
);

console.log("Deploy requestId:", receipt.requestId);

const deployResult = await waitForSuccess(client, receipt, "deploy");
console.log("Assigned applicationId:", deployResult.applicationId);
```

Read the assigned `applicationId` only after [`waitForSuccess`](#waiting-for-completion) returns a successful `DeployRequestCompleted` event.

To connect an external trigger contract that can enqueue `TRUSTPROCESS` requests, replace just the `const receipt = ...` statement above with the following call. Keep the same `waitForSuccess(client, receipt, "deploy")` check.

```typescript
const receipt = await client.submitDeployRequestWithTriggerAndWaitForRequestId(
  PROTOCOL_VERSION,
  maxFee,
  wasmSha256,
  undefined,          // constructorParams (undefined if the app needs none)
  triggerAddress,     // external trigger contract address
);
```

---

## Application-level (Plaintext) Events

Some apps emit public `AppEvent`s alongside per-user `UserEvent`s. The indexed `eventSubType` must match the exact `bytes32` value emitted by the app. This example assumes an app that pads the label `global_state_snapshot` with zeros. For a Nova invoice receipt, pass the receipt hash directly or use `undefined` to omit the subtype filter.

```typescript
import { encodeBytes32String } from "ethers";

const appEvents = await client.getAppEvents(
  currentBlock,                 // fromBlock (upper bound)
  deployBlock,                  // toBlock (lower bound)
  applicationId,
  undefined,                    // requestId filter (or undefined)
  encodeBytes32String("global_state_snapshot"),
);

for (const ev of appEvents) {
  console.log(ev.eventSubType, ev.data);
}
```

---

## Withdrawals (Pull Payments / Claims)

After a withdrawal is processed by the WASM application, the smart contract credits the destination address via pull-payment, tracked per token. The recipient must explicitly claim their funds:

```typescript
import { ETH_TOKEN } from "@horizen/vela-common-ts";

// Check pending claims for an address (per token)
const pending = await client.getPendingClaims(ETH_TOKEN, userAddress);
console.log("Pending withdrawal:", pending, "wei");

// Claim funds
if (pending > 0n) {
  const tx = await client.claim(ETH_TOKEN, userAddress);
  await tx.wait();
  console.log("Claim completed");
}

// For an ERC-20 token, pass its contract address instead of ETH_TOKEN
// const erc20Pending = await client.getPendingClaims(erc20Address, userAddress);
// await (await client.claim(erc20Address, userAddress)).wait();
```

---

## Low-Level Encryption / Decryption

This standalone example uses two temporary key pairs to show what each party needs. The sender uses the recipient's public key to encrypt the message. The recipient uses the sender's public key to decrypt it. Each party keeps its own private key.

```typescript
import {
  generateKeyPair,
  encrypt,
  decrypt,
  stringToBytes,
  bytesToString,
} from "@horizen/vela-common-ts";

const sender = await generateKeyPair();
const recipient = await generateKeyPair();

const ciphertext = await encrypt(
  sender.privateKey,
  recipient.publicKey,
  stringToBytes("hello world")
);

const plaintext = await decrypt(
  recipient.privateKey,
  sender.publicKey,
  ciphertext
);
console.log(bytesToString(plaintext)); // "hello world"
```

The encryption scheme:
1. **ECDH** on P-521 curve → 528-bit shared secret
2. **HKDF-SHA256** → 256-bit AES key
3. **AES-256-GCM** with random 12-byte nonce and 128-bit auth tag
4. Output format: `[nonce (12 bytes) || ciphertext || auth tag]`

This format is compatible with the Go implementation in the Executor — messages encrypted in TypeScript can be decrypted by the TEE, and vice versa.

If you already have an AES-256-GCM `CryptoKey` with both `encrypt` and `decrypt` usages, you can use the AES helpers directly.

```typescript
import { encryptWithAES, decryptWithAES } from "@horizen/vela-common-ts";

export async function roundTrip(aesKey: CryptoKey, plainBytes: Uint8Array) {
  const encrypted = await encryptWithAES(aesKey, plainBytes);
  return decryptWithAES(aesKey, encrypted);
}
```

---

## Utility Functions

```typescript
import {
  hexToBytes,     // "0xabcd" → Uint8Array
  bytesToHex,     // Uint8Array → "abcd" (no 0x prefix)
  stringToBytes,  // "hello" → Uint8Array (UTF-8)
  bytesToString,  // Uint8Array → "hello" (UTF-8)
} from "@horizen/vela-common-ts";
```

---

## Full API Reference

### VelaClient Methods

| Method | Description |
|--------|-------------|
| `submitRequest(protocolVersion, applicationId, requestType, payload, tokenAddress, assetAmount, maxFeeValue)` | Submit a PROCESS / DEANONYMIZATION / ASSOCIATEKEY request (returns transaction response) |
| `submitRequestAndWaitForRequestId(...)` | Same signature as `submitRequest`; waits for receipt and returns `RequestReceipt` |
| `submitDeployRequest(protocolVersion, maxFeeValue, wasmSha256, constructorParams?)` | Submit a DEPLOYAPP request (caller must hold `DEPLOYER_ROLE`) |
| `submitDeployRequestAndWaitForRequestId(...)` | Same as `submitDeployRequest`; returns `RequestReceipt` |
| `submitDeployRequestWithTrigger(protocolVersion, maxFeeValue, wasmSha256, constructorParams, trigger)` | Deploy and register an external `trigger` contract for the app (`ProcessorEndpoint.submitDeployRequestWithTrigger`); the trigger can enqueue `TRUSTPROCESS` requests |
| `submitDeployRequestWithTriggerAndWaitForRequestId(...)` | Same as `submitDeployRequestWithTrigger`; returns `RequestReceipt` |
| `approveToken(tokenAddress, amount)` | ERC-20 `approve` for the ProcessorEndpoint (required before non-ETH `submitRequest`) |
| `encryptForTee(data)` | Encrypt data for the TEE using ECDH |
| `getTeePublicKey()` | Get the TEE's P-521 public key from the contract |
| `getSignerKeyPair()` | Derive the user's P-521 key pair from their wallet |
| `getRequestCompletedEvent(requestId, fromBlock, toBlock)` | Query for PROCESS/DEANONYMIZATION/ASSOCIATEKEY/TRUSTPROCESS completion (returns `RequestResult`, whose `status` is `0n` on success) |
| `getDeployRequestCompletedEvent(applicationId, requestId, fromBlock, toBlock)` | Query for DEPLOYAPP completion. Supply at least one of `applicationId` and `requestId`. Pass `undefined` for any unused argument. |
| `getCurrentUserEvents(fromBlock, toBlock, applicationId, requestId, eventSubType, filter, stopAtFirst)` | Decrypt per-user `UserEvent`s and filter their payloads. Pass a `bytes32` hex string or `undefined` for `eventSubType`. |
| `getAppEvents(fromBlock, toBlock, applicationId, requestId, eventSubType)` | Get plaintext application-level `AppEvent`s. Pass all five arguments. Use `undefined` for each unused filter and a `bytes32` hex string to filter by subtype. |
| `decryptAndFilterEvents(events, filter, stopAtFirst)` | Decrypt and filter raw contract events |
| `getPendingClaims(tokenAddress, payee)` | Check pending withdrawal balance per token for an address |
| `claim(tokenAddress, payee)` | Execute pull-payment claim of pending balance |

### Enums

| Export | Description |
|--------|-------------|
| `RequestType` | `DEPLOYAPP`, `PROCESS`, `DEANONYMIZATION`, `ASSOCIATEKEY` |

For the additional contract value `TRUSTPROCESS` and the local `ErrorCode` enum, see [Request Types](#request-types) and [Error Codes](#error-codes).

### Crypto Exports

| Export | Description |
|--------|-------------|
| `encrypt(privateKey, publicKey, message)` | ECDH + AES-256-GCM encryption |
| `decrypt(privateKey, publicKey, ciphertext)` | ECDH + AES-256-GCM decryption |
| `encryptWithAES(key, message)` | Direct AES-256-GCM encryption |
| `decryptWithAES(key, ciphertext)` | Direct AES-256-GCM decryption |
| `deriveP521PrivateKeyFromSigner(signer, useAltSign, ...)` | Derive P-521 from wallet |
| `deriveKeyPairFromHKDF(ikm, salt, info)` | Derive P-521 from HKDF |
| `deriveKeyPairFromSeed(seed)` | Derive P-521 from seed (SHA-512) |
| `generateKeyPair()` | Generate random P-521 key pair |
| `importPublicKeyFromHex(hex)` | Import public key from hex |
| `exportPublicKeyToHex(key)` | Export public key to hex |
| `importPrivateKeyFromHex(hex)` | Import private key from hex (d value) |
| `importPrivateKeyFromJWK(jwk)` | Import private key from JWK |
| `exportPrivateKeyToJWK(key)` | Export private key to JWK |

### Subgraph Exports

| Export | Description |
|--------|-------------|
| `createSubgraphClient(endpoint, timeoutMs?)` | Create a subgraph client instance |
| `fetchAndDecryptUserEvents(client, teePubKey, privKey, appId, requestId, subType, limit, filter?)` | Fetch and decrypt events with pagination (`requestId` may be `undefined`; `subType` is a bytes32 hex or `string[]`) |
| `userEventSortKey(event)` | Compute sort key for pagination cursor |
| `MockSubgraphClient` | Mock implementation for testing |

### Constants

| Export | Value | Description |
|--------|-------|-------------|
| `PROTOCOL_VERSION` | `0` | Current on-chain protocol version expected by `submitRequest` / `submitDeployRequest` |
| `ETH_TOKEN` | `ZeroAddress` | Sentinel `tokenAddress` value representing native ETH |
| `CHALLENGE` | `"horizen"` | Default challenge prefix for key derivation |
| `HKDF_SALT` | `Uint8Array(0)` | Default HKDF salt (empty) |
| `HKDF_INFO` | `Uint8Array(0)` | Default HKDF info (empty) |
| `SUBTYPE_KEY_MESSAGE` | `"subtype-key-v1"` | Message signed to derive the seed for privacy-preserving event sub-types |
| `DEFAULT_SUBTYPE_N` | `50` | Number of HMAC-derived sub-types produced from a seed |

### Seed / Subtype Helpers

| Export | Description |
|--------|-------------|
| `generateSeed(secp256k1PrivateKey)` | Sign `keccak256(SUBTYPE_KEY_MESSAGE)` with a raw 32-byte secp256k1 private key → 65-byte seed (synchronous) |
| `encryptSeed(seed, userP521PrivateKey, enclaveP521PublicKey)` | ECDH-encrypt the seed (→ 93-byte envelope) for inclusion in the 226-byte `ASSOCIATEKEY` payload |
| `buildAssociateKeyPayload(p521PublicKey, encryptedSeed?)` | Build the ASSOCIATEKEY payload: 133 bytes (public key only) or 226 bytes (public key + encrypted seed) |
| `generateSubtypeSet(seed, n?)` | Produce `n` HMAC-derived sub-type strings from the seed |
