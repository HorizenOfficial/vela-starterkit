// A single client lifetime. Each restart reads hashes, never a live transaction or continuation.
// The test supplies the original public payment parameters again on every launch.
import assert from "node:assert/strict";
import { existsSync, readFileSync, renameSync, unlinkSync, writeFileSync } from "node:fs";
import { Interface, getAddress, id, isHexString } from "ethers";
import {
  ETH_TOKEN, PROTOCOL_VERSION, RequestType, VelaClient, bytesToString,
} from "@horizen/vela-common-ts";
import { localAdmin, rpc } from "./nova_client.mjs";
import { deposit, payWithTestUsdc, privateTransfer, waitForSuccess } from "./payments.js";

const intent = JSON.parse(readFileSync(0, "utf8"));
const { processor, auth, sender, recipient, usdc, nonce, invoice } = intent;
const [app, amount, payment, budget] = [intent.app, intent.deposit, intent.payment, intent.budget].map(BigInt);
const checkpointOnly = process.argv[2] === "checkpoint";
const broadcast = process.argv[2] === "broadcast";
const reconcile = ["locate", "guard", "saved"].includes(process.argv[2]);
const control = checkpointOnly || process.argv[2] === "control" || process.argv[2] === "guard";
const pending = control ? "control.pending" : "pending.json";
const journal = control ? "control.json" : "payment.json";
const intentFile = control ? "control.hash" : "intent.hash";
const abi = new Interface([
  "function approve(address,uint256)",
  "function submitRequest(uint8,uint64,uint8,bytes,address,uint256,uint256)",
  "event RequestSubmitted(uint64 indexed app,bytes32 indexed id,address indexed sender,address facilitator)",
]);

// Distinguish a deliberate refusal from an SDK error or a crashed test.
function requireMatch(condition, reason) {
  if (!condition) {
    writeFileSync(1, reason);
    process.exit(2);
  }
}

function readJournal(path = journal) {
  try {
    return JSON.parse(readFileSync(path, "utf8"));
  } catch (error) {
    if (error instanceof SyntaxError) requireMatch(false, "invalid journal");
    if (error.code === "ENOENT") requireMatch(false, "missing journal");
    throw error;
  }
}

async function recover(hash, index) {
  const [tx, receipt] = await Promise.all([rpc.getTransaction(hash), rpc.getTransactionReceipt(hash)]);
  requireMatch(tx && receipt, "missing receipt");
  requireMatch(tx.chainId === 31337n && tx.hash === hash && receipt.hash === hash &&
    tx.blockHash === receipt.blockHash && receipt.status === 1, "invalid receipt");
  requireMatch(tx.from === sender && tx.nonce === nonce + index, "unexpected sender or nonce");
  if (!index) {
    requireMatch(tx.to === usdc && tx.value === 0n &&
      tx.data === abi.encodeFunctionData("approve", [processor, amount]), "unexpected approval");
    return tx;
  }
  requireMatch(tx.to === processor && tx.value === budget, "unexpected processor or fee");
  const [version, target, kind, payload, token, value, fee] = abi.decodeFunctionData("submitRequest", tx.data);
  requireMatch(target === app && version === BigInt(PROTOCOL_VERSION) &&
    kind === BigInt(RequestType.PROCESS) && fee === budget, "unexpected request");
  if (index === 1) {
    requireMatch(payload === "0x" && token === usdc && value === amount, "unexpected deposit");
  } else {
    requireMatch(payload !== "0x" && token === ETH_TOKEN && value === 0n, "unexpected transfer");
  }
  const topic = abi.getEvent("RequestSubmitted").topicHash;
  const events = receipt.logs.filter(log => log.address === processor && log.topics[0] === topic);
  requireMatch(events.length === 1, "ambiguous request");
  const { args } = abi.parseLog(events[0]);
  requireMatch(args.app === app && args.sender === sender, "unexpected request owner");
  return { requestId: args.id, transactionReceipt: receipt };
}

async function main() {
  await localAdmin();
  const signer = await rpc.getSigner(sender);
  assert.equal(await signer.getAddress(), sender);
  const client = new VelaClient(signer, false, auth, processor);
  const hashes = readJournal();
  requireMatch(Array.isArray(hashes) && hashes.length <= 3 &&
    hashes.every(h => isHexString(h, 32)) && new Set(hashes).size === hashes.length, "invalid journal");
  const [approval, funding, transfer] = await Promise.all(hashes.map(recover));

  // The approval and deposit cannot tell us who should receive the later transfer.
  // Pin the original intent separately so changed inputs cannot redirect the retry.
  const fingerprint = id(JSON.stringify([
    processor, auth, sender, nonce, app.toString(), usdc, amount.toString(),
    recipient, payment.toString(), budget.toString(), invoice,
  ]));
  if (reconcile) {
    requireMatch(existsSync(pending), "missing checkpoint");
    requireMatch(readFileSync(intentFile, "utf8") === fingerprint, "changed intent");
    const marker = readJournal(pending);
    // A previous lookup may have committed the hash but stopped before unlink.
    const recorded = hashes.length > 0 && marker?.nonce === nonce + hashes.length - 1;
    const index = recorded ? hashes.length - 1 : hashes.length;
    requireMatch(index < 3, "invalid checkpoint");
    const { findAccepted } = await import("./broadcast_recovery.mjs");
    const hash = await findAccepted(marker, sender, nonce + index, requireMatch);
    if (recorded) {
      // recover() validated all journal entries above, including this one.
      requireMatch(hashes[index] === hash, "different saved hash");
    } else {
      await recover(hash, index);
      saveHash(hash);
      if (process.argv[2] === "saved") process.exit(79);
    }
    unlinkSync(pending);
    process.exit(78);
  }
  requireMatch(!existsSync(pending), "unresolved broadcast");
  if (!hashes.length) {
    await checkNonce();
    try {
      writeFileSync(intentFile, fingerprint, { flag: "wx", mode: 0o600 });
    } catch (error) {
      if (error.code !== "EEXIST") throw error;
      // An unchanged nonce cannot prove that a previous send never reached the node.
      requireMatch(readFileSync(intentFile, "utf8") === fingerprint, "changed intent");
      requireMatch(false, "approval outcome unknown");
    }
    if (checkpointOnly) process.exit(76);
  } else {
    requireMatch(readFileSync(intentFile, "utf8") === fingerprint, "changed intent");
  }

  function saveHash(hash) {
    assert.ok(isHexString(hash, 32));
    writeFileSync(journal + ".tmp", JSON.stringify([...hashes, hash]), { mode: 0o600 });
    renameSync(journal + ".tmp", journal);
  }

  async function submit(send) {
    if (broadcast) {
      const { loseReply } = await import("./broadcast_recovery.mjs");
      await loseReply(intent, nonce + hashes.length, send);
      process.exit(77);
    }
    saveHash((await send(client)).hash);
    // Stop before tx.wait(), event polling or any in-memory continuation.
    process.exit(75);
  }

  const writer = {
    // After restart the guide can wait on the original approval and check allowance.
    approveToken: async (token, value) => {
      assert.equal(token, usdc);
      assert.equal(value, amount);
      return approval ?? submit(c => c.approveToken(token, value));
    },
    encryptForTee: data => client.encryptForTee(data),
    submitRequest: (...args) => submit(c => c.submitRequest(...args)),
  };
  async function checkNonce() {
    // An incomplete checkpoint must never trigger an automatic resend.
    for (const tag of ["latest", "pending"]) {
      requireMatch(await rpc.getTransactionCount(sender, tag) === nonce + hashes.length, "stale journal");
    }
  }

  if (!funding) {
    if (approval) {
      await checkNonce();
      await deposit(writer, app, usdc, amount, budget);
    } else {
      await payWithTestUsdc(writer, app, recipient, usdc, budget);
    }
    assert.fail("expected to stop after sending");
  }

  const ids = [];
  for (const request of [funding, transfer]) {
    if (!request) {
      await checkNonce();
      await privateTransfer(writer, app, recipient, usdc, payment, budget, invoice);
      assert.fail("expected to stop after sending");
    }
    const event = await waitForSuccess(client, request);
    assert.equal(event.applicationId, app);
    assert.equal(event.requestId, request.requestId);
    assert.equal(event.status, 0n);
    const data = await client.getCurrentUserEvents(
      undefined, request.transactionReceipt.blockNumber, app, request.requestId, undefined, () => true, false,
    );
    assert.equal(data.length, 1);
    const entry = JSON.parse(bytesToString(data[0]));
    assert.equal(getAddress(entry.tokenAddress), usdc);
    if (request === funding) {
      assert.equal(entry.type, "deposit");
      assert.equal(BigInt(entry.amount), amount);
    } else {
      requireMatch(entry.type === "transfer_sent" && BigInt(entry.amount) === payment &&
        getAddress(entry.to) === recipient && entry.invoice_id === invoice, "unexpected payment");
    }
    ids.push(request.requestId);
  }
  writeFileSync(1, JSON.stringify(ids));
}

try {
  await main();
} catch (error) {
  const location = error.stack?.match(/(?:restart_payment|broadcast_recovery)\.mjs:\d+:\d+/)?.[0];
  console.error("Client failed", error.code ?? error.name, location);
  process.exitCode = 1;
} finally {
  rpc.destroy();
}
