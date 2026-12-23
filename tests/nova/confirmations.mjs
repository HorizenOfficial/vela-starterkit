// Exercise the Starter Kit guide against a disposable local Nova stack.
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { Contract, JsonRpcProvider, Wallet, parseEther, toQuantity } from "ethers";
import {
  ETH_TOKEN, PROTOCOL_VERSION, RequestType, VelaClient, bytesToString, exportPublicKeyToHex, hexToBytes,
} from "@horizen/vela-common-ts";
import { deposit, waitForSuccess } from "./payments.js";

const [processor, auth] = process.argv.slice(2);
const fee = 100n;
const rpc = new JsonRpcProvider("http://chain:8545", 31337, { cacheTimeout: -1 });
rpc.pollingInterval = 250;
let stage = "preflight";

async function upload() {
  const wasm = await readFile("payment_app.wasm");
  const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", wasm));
  const form = new FormData();
  form.append("wasm", new Blob([wasm]), "app.wasm");
  const response = await fetch("http://authorityservice:8081/deploy/upload", {
    method: "POST", body: form, signal: AbortSignal.timeout(15000),
  });
  assert.equal(response.status, 200);
  const artifact = await response.json();
  assert.equal(artifact.wasmSha256, Buffer.from(digest).toString("hex"));
  assert.equal(artifact.artifactId, "sha256:" + artifact.wasmSha256);
  return digest;
}

async function submitOnce(signer, submit) {
  const before = await rpc.getTransactionCount(signer.address);
  const receipt = await submit();
  assert.equal(receipt.transactionReceipt.status, 1);
  assert.match(receipt.requestId, /^0x[0-9a-f]{64}$/i);
  return {
    receipt,
    async checkNonce() {
      assert.equal(await rpc.getTransactionCount(signer.address), before + 1);
    },
  };
}

async function expectFailure(client, submission, kind, expectedCode) {
  const { receipt } = submission;
  const { requestId, transactionReceipt: { blockNumber } } = receipt;
  let error;
  try {
    await waitForSuccess(client, receipt, kind);
  } catch (e) {
    error = e;
  }
  assert.ok(error instanceof Error, "expected the guide to reject the request");
  const event = kind === "deploy"
    ? await client.getDeployRequestCompletedEvent(undefined, requestId, undefined, blockNumber)
    : await client.getRequestCompletedEvent(requestId, undefined, blockNumber);
  assert.ok(event, "missing final event, a timeout is not a rejection");
  assert.equal(event.requestId, requestId);
  assert.equal(event.status, 1n);
  assert.equal(event.errorCode, expectedCode);
  assert.equal(error.message, `Request ${requestId} failed (${event.errorCode}): ${event.errorMessage}`);
  await submission.checkNonce();
  console.log("Rejected", kind, requestId, "status", String(event.status), "code", String(event.errorCode));
  return event;
}

async function main() {
  assert.equal((await rpc.getNetwork()).chainId, 31337n);
  assert.match(await rpc.send("web3_clientVersion", []), /anvil/i);
  const admin = await rpc.getSigner(0);
  const deployer = new VelaClient(admin, false, auth, processor);
  const endpoint = new Contract(processor, [
    "function appCustody(uint64,address) view returns (uint256)",
  ], rpc);
  stage = "upload";
  const digest = await upload();
  const deploy = params => submitOnce(admin, () => deployer.submitDeployRequestAndWaitForRequestId(
    PROTOCOL_VERSION, fee, digest, params,
  ));

  stage = "rejected deployment";
  const failed = await deploy({ allowedTokens: ["not-a-token-address"] });
  const denied = await expectFailure(deployer, failed, "deploy", 10n);
  assert.match(denied.errorMessage, /invalid token address/);

  stage = "valid deployment";
  const valid = await deploy({});
  const active = await waitForSuccess(deployer, valid.receipt, "deploy");
  const app = active.applicationId;
  assert.equal(active.requestId, valid.receipt.requestId);
  assert.equal(active.status, 0n);
  assert.ok(app > 0n);
  assert.notEqual(valid.receipt.requestId, failed.receipt.requestId);
  assert.notEqual(app, denied.applicationId);
  await valid.checkNonce();
  const custody = () => endpoint.appCustody(app, ETH_TOKEN);
  assert.equal(await custody(), 0n);
  console.log("PASS deployment rejected, new deployment confirmed", String(app));

  stage = "rejected registration";
  const signer = Wallet.createRandom().connect(rpc);
  await rpc.send("anvil_setBalance", [signer.address, toQuantity(parseEther("5"))]);
  const user = new VelaClient(signer, false, auth, processor);
  const register = data => submitOnce(signer, () => user.submitRequestAndWaitForRequestId(
    PROTOCOL_VERSION, app, RequestType.ASSOCIATEKEY, data, ETH_TOKEN, 0n, fee,
  ));
  // Same invalid registration fixture as Vela's executor tests.
  const rejected = await register(new Uint8Array(226));
  const rejectedEvent = await expectFailure(user, rejected, "request", 7n);
  assert.equal(rejectedEvent.applicationId, app);
  assert.equal(await custody(), 0n);
  console.log("PASS registration rejected, custody unchanged");

  stage = "delayed registration";
  const pub = hexToBytes(await exportPublicKeyToHex((await user.getSignerKeyPair()).publicKey));
  const accepted = await register(pub);
  const { requestId, transactionReceipt: { blockNumber } } = accepted.receipt;
  assert.notEqual(requestId, rejected.receipt.requestId);
  // Hide only indexed completions, so early polls while the manager is
  // still processing do not count toward the two simulated misses.
  let polls = 0;
  let hidden = 0;
  const view = {
    async getRequestCompletedEvent(id, upper, lower) {
      assert.equal(id, requestId);
      assert.equal(lower, blockNumber);
      assert.equal(upper, undefined);
      polls++;
      const event = await user.getRequestCompletedEvent(id, upper, lower);
      if (event && hidden < 2) {
        assert.equal(event.requestId, requestId);
        assert.equal(event.status, 0n);
        hidden++;
        return undefined;
      }
      return event;
    },
  };
  const confirmation = await waitForSuccess(view, accepted.receipt);
  assert.equal(hidden, 2);
  assert.ok(polls >= 3);
  assert.equal(confirmation.requestId, requestId);
  assert.equal(confirmation.applicationId, app);
  assert.equal(confirmation.status, 0n);
  await accepted.checkNonce();
  console.log("PASS original registration confirmed", requestId, "polls", polls, "hidden", hidden, "submissions 1");

  stage = "deposit control";
  const amount = parseEther("1");
  const funding = await submitOnce(signer, () => deposit(user, app, ETH_TOKEN, amount, fee));
  const payment = await waitForSuccess(user, funding.receipt);
  assert.equal(payment.requestId, funding.receipt.requestId);
  assert.equal(payment.status, 0n);
  assert.equal(payment.applicationId, app);
  const events = await user.getCurrentUserEvents(
    undefined, funding.receipt.transactionReceipt.blockNumber, app, payment.requestId, undefined, () => true, false,
  );
  assert.equal(events.length, 1);
  assert.equal(BigInt(JSON.parse(bytesToString(events[0])).balance), amount);
  assert.equal(await custody(), amount);
  await funding.checkNonce();
  console.log("PASS registered wallet received 1 ETH, private balance and custody agree");
}

try {
  await main();
} catch (error) {
  // Avoid logging wallet material, the request payload or a raw RPC response.
  const location = error.stack?.match(/confirmations\.mjs:\d+:\d+/)?.[0];
  console.error("FAIL", stage, error.code ?? error.name, location);
  process.exitCode = 1;
} finally {
  rpc.destroy();
}
