// Exercise the unmodified guide through polling timeouts or lost RPC responses on local Anvil.
import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { readFile, unlink, writeFile } from "node:fs/promises";
import { setTimeout as sleep } from "node:timers/promises";
import {
  Contract, ContractFactory, Wallet, getAddress, parseEther, solidityPackedKeccak256, toQuantity, toUtf8Bytes,
} from "ethers";
import {
  ETH_TOKEN, PROTOCOL_VERSION, RequestType, VelaClient, bytesToString, exportPublicKeyToHex, hexToBytes,
} from "@horizen/vela-common-ts";
import { localAdmin, rpc, upload } from "./nova_client.mjs";
import { PaymentTimeout, payWithTestUsdc, waitForSuccess } from "./payments.js";

const [processor, auth, mode] = process.argv.slice(2);
const rpcRecovery = mode === "rpc";
const hashRecovery = mode === "hash";
const preparation = mode === "preparation";
const broadcast = mode === "broadcast";
const restarting = mode === "restart" || broadcast;
let disconnect;
const supply = 10_000_000n;
const deposit = 1_234_567n;
const payment = 654_321n;
const budget = 100n;
const invoice = "INV-2025-001";
let stage = "preflight";

async function checkpoint(signal, response) {
  await writeFile(signal, "");
  while (!existsSync(response)) await sleep(100);
}

async function mined(tx) {
  const receipt = await tx.wait();
  assert.equal(receipt.status, 1);
  assert.ok(receipt.fee > 0n);
  return receipt;
}

async function deployToken(admin, endpoint, owner) {
  const factory = new ContractFactory([
    "constructor(string,string,uint8)",
    "function decimals() view returns (uint8)",
    "function mint(address,uint256)",
    "function balanceOf(address) view returns (uint256)",
    "function allowance(address,address) view returns (uint256)",
    "event Approval(address indexed owner,address indexed spender,uint256 value)",
    "event Transfer(address indexed from,address indexed to,uint256 value)",
  ], (await readFile("mock.hex", "utf8")).trim(), admin);
  const token = await factory.deploy("Test USD Coin", "USDC", 6);
  await token.waitForDeployment();
  assert.equal(await token.decimals(), 6n);
  const list = new Contract(await endpoint.tokenAllowlist(), [
    "function addAllowedToken(address)",
    "function isAllowedToken(address) view returns (bool)",
  ], admin);
  await mined(await list.addAllowedToken(token.target));
  assert.equal(await list.isAllowedToken(token.target), true);
  await mined(await token.mint(owner, supply));
  return token;
}

async function register(signer, app) {
  const client = new VelaClient(signer, false, auth, processor);
  const key = await exportPublicKeyToHex((await client.getSignerKeyPair()).publicKey);
  const receipt = await client.submitRequestAndWaitForRequestId(
    PROTOCOL_VERSION, app, RequestType.ASSOCIATEKEY, hexToBytes(key), ETH_TOKEN, 0n, budget,
  );
  const event = await waitForSuccess(client, receipt);
  assert.equal(event.requestId, receipt.requestId);
  assert.equal(event.applicationId, app);
  return client;
}

async function main() {
  const admin = await localAdmin();
  const endpoint = new Contract(processor, [
    "function tokenAllowlist() view returns (address)",
    "function minFeePerRequest() view returns (uint256)",
    "function appCustody(uint64,address) view returns (uint256)",
    "function totalAppCustody(address) view returns (uint256)",
    "function totalPendingClaims(address) view returns (uint256)",
    "event RequestSubmitted(uint64 indexed app,bytes32 indexed id,address indexed sender,address facilitator)",
    "event RequestCompleted(uint64 indexed app,bytes32 indexed id,uint256 fee,uint8 status,uint8 code,string message)",
    "event UserEvent(uint64 indexed app,bytes32 indexed id,bytes32 indexed subType,bytes data)",
    "event AppEvent(uint64 indexed app,bytes32 indexed id,bytes32 indexed subType,bytes data)",
  ], rpc);
  const alice = restarting ? await rpc.getSigner(8) : Wallet.createRandom().connect(rpc);
  const bob = Wallet.createRandom().connect(rpc);
  for (const wallet of [alice, bob]) {
    await rpc.send("anvil_setBalance", [wallet.address, toQuantity(parseEther("5"))]);
  }
  const sender = alice.address;
  const recipient = bob.address;
  stage = "deploy mock USDC";
  const token = await deployToken(admin, endpoint, sender);
  const usdc = token.target;
  stage = "deploy payment app";
  const deployer = new VelaClient(admin, false, auth, processor);
  // The payment WASM looks up allowed tokens by their lowercase hex address.
  const deployment = await deployer.submitDeployRequestAndWaitForRequestId(
    PROTOCOL_VERSION, budget, await upload(), { allowedTokens: [usdc.toLowerCase()] },
  );
  const active = await waitForSuccess(deployer, deployment, "deploy");
  const app = active.applicationId;
  assert.ok(app > 0n);
  stage = "register wallets";
  const payer = await register(alice, app);
  const payee = await register(bob, app);
  const pending = owner => payer.getPendingClaims(ETH_TOKEN, owner);
  // Exclude the registration refund from payment accounting.
  if (await pending(sender)) await mined(await payer.claim(ETH_TOKEN, sender));
  const baseline = {
    from: (await rpc.getBlockNumber()) + 1,
    nonce: await rpc.getTransactionCount(sender),
    balance: await rpc.getBalance(sender),
    bobBalance: await rpc.getBalance(recipient),
    bobPending: await pending(recipient),
  };
  assert.equal(await pending(sender), 0n);
  const minimum = await endpoint.minFeePerRequest();
  const fees = [35n, 50n].map(n => n > minimum ? n : minimum);
  assert.ok(fees.every(n => n < budget));
  const requests = [];
  const costs = [];
  let claim;
  const log = (label, data) => console.log(label, JSON.stringify(data,
    (_, value) => typeof value === "bigint" ? value.toString() : value));

  async function privateEvents(client, request) {
    const data = await client.getCurrentUserEvents(
      undefined, request.transactionReceipt.blockNumber, app, request.requestId, undefined, () => true, false,
    );
    return data.map(value => JSON.parse(bytesToString(value)));
  }

  async function verify(label, completed) {
    stage = label;
    const ids = requests.map(r => r.requestId);
    const settled = ids.slice(0, completed);
    const logs = name => endpoint.queryFilter(endpoint.filters[name](app), baseline.from);
    stage = label + " chain events";
    const submissions = await logs("RequestSubmitted");
    const results = await logs("RequestCompleted");
    const users = await logs("UserEvent");
    const invoices = await logs("AppEvent");
    assert.deepEqual(submissions.map(e => e.args.id), ids);
    assert.deepEqual(results.map(e => e.args.id), settled);
    assert.deepEqual(users.map(e => e.args.id), completed === 2 ? [...settled, ids[1]] : settled);
    assert.deepEqual(invoices.map(e => e.args.id), settled.slice(1));
    for (const [i, event] of submissions.entries()) {
      assert.equal(event.args.sender, sender);
      assert.equal(event.transactionHash, requests[i].transactionReceipt.hash);
    }
    let refund = 0n;
    for (const [i, event] of results.entries()) {
      assert.equal(event.args.status, 0n);
      assert.equal(event.args.code, 0n);
      assert.equal(event.args.fee, fees[i]);
      refund += budget - event.args.fee;
    }
    stage = label + " wallet events";
    let alicePrivate = 0n;
    let bobPrivate = 0n;
    for (const [i, request] of requests.entries()) {
      const sent = await privateEvents(payer, request);
      const received = await privateEvents(payee, request);
      assert.equal(sent.length, i < completed ? 1 : 0);
      assert.equal(received.length, i < completed && i === 1 ? 1 : 0);
      if (i >= completed) continue;
      for (const event of [...sent, ...received]) {
        assert.equal(getAddress(event.tokenAddress), usdc);
        assert.equal(BigInt(event.amount), i ? payment : deposit);
      }
      alicePrivate = BigInt(sent[0].balance);
      assert.equal(sent[0].type, i ? "transfer_sent" : "deposit");
      assert.equal(alicePrivate, i ? deposit - payment : deposit);
      if (i === 1) {
        const credit = received[0];
        assert.equal(credit.type, "transfer_received");
        assert.equal(getAddress(sent[0].to), recipient);
        assert.equal(getAddress(credit.from), sender);
        assert.equal(credit.nonce, sent[0].nonce);
        assert.equal(sent[0].invoice_id, invoice);
        assert.equal(credit.invoice_id, invoice);
        bobPrivate = BigInt(credit.balance);
        assert.equal(bobPrivate, payment);
        const bytes = toUtf8Bytes(invoice);
        assert.equal(invoices[0].args.subType, solidityPackedKeccak256(
          ["uint32", "bytes", "address", "address", "uint256", "address"],
          [bytes.length, bytes, sender, usdc, payment, recipient],
        ));
      }
    }

    assert.equal(alicePrivate + bobPrivate, completed ? deposit : 0n);
    stage = label + " token checks";
    const approvals = await token.queryFilter(token.filters.Approval(sender, processor), baseline.from);
    assert.deepEqual(approvals.map(e => e.args.value), [deposit]);
    assert.equal(approvals[0].transactionHash, costs[0].hash);
    const pulls = await token.queryFilter(token.filters.Transfer(sender, processor), baseline.from);
    assert.deepEqual(pulls.map(e => e.args.value), [deposit]);
    assert.equal(pulls[0].transactionHash, requests[0].transactionReceipt.hash);
    assert.equal(await token.balanceOf(sender), supply - deposit);
    assert.equal(await token.balanceOf(recipient), 0n);
    assert.equal(await token.allowance(sender, processor), 0n);
    assert.equal(await token.balanceOf(processor), deposit);
    assert.equal(await endpoint.appCustody(app, usdc), deposit);
    assert.equal(await endpoint.totalAppCustody(usdc), deposit);
    assert.equal(await endpoint.totalPendingClaims(usdc), 0n);
    assert.equal(await endpoint.appCustody(app, ETH_TOKEN), 0n);
    stage = label + " fees";
    assert.equal(await pending(sender), claim ? 0n : refund);
    assert.equal(await pending(recipient), baseline.bobPending);
    assert.equal(await rpc.getBalance(recipient), baseline.bobBalance);
    assert.equal(await rpc.getTransactionCount(sender), baseline.nonce + costs.length);
    assert.equal(await rpc.getTransactionCount(sender, "pending"), baseline.nonce + costs.length);
    const gas = costs.reduce((sum, tx) => sum + tx.fee, 0n);
    const spent = baseline.balance - await rpc.getBalance(sender);
    assert.equal(spent, gas + budget * BigInt(ids.length) - (claim ? refund : 0n));
    log(label, { ids, completed, alicePrivate, bobPrivate, custody: deposit, refund, gas, spent });
  }

  if (restarting) {
    // The observer stays online. No transaction, receipt or callback is passed to a client.
    const { spawnSync } = await import("node:child_process");
    const intent = { processor, auth, sender, recipient, usdc, app, deposit, payment, budget, invoice,
      nonce: baseline.nonce };
    const hashes = [];
    const journal = "payment.json";
    const pids = new Set();
    await writeFile(journal, "[]", { mode: 0o600 });
    const readHashes = async () => JSON.parse(await readFile(journal, "utf8"));

    function launch(status, overrides = {}, action = "control") {
      const args = ["--experimental-global-webcrypto", "restart_payment.mjs"];
      if (status === 2) args.push(action);
      if (status === 77) args.push("broadcast");
      if (status === 78) args.push("locate");
      if (status === 79) args.push("saved");
      if (status === 76) args.push("checkpoint");
      const result = spawnSync(process.execPath, args, {
        input: JSON.stringify({ ...intent, ...overrides },
          (_, value) => typeof value === "bigint" ? value.toString() : value),
        encoding: "utf8", timeout: 180_000,
      });
      assert.ifError(result.error);
      assert.ok(!pids.has(result.pid));
      pids.add(result.pid);
      if (result.status !== status) {
        // Do not print arbitrary RPC errors, transaction data or wallet material.
        const location = result.stderr.match(/(?:restart_payment|broadcast_recovery)\.mjs:\d+:\d+/)?.[0];
        console.error("Unexpected client exit", result.status, location);
      }
      assert.equal(result.status, status);
      return result.stdout;
    }

    async function refuse(reason, overrides = {}, fixture = hashes) {
      stage = "restart guard: " + reason;
      const contents = typeof fixture === "string" ? fixture : JSON.stringify(fixture);
      if (fixture !== null) await writeFile("control.json", contents, { mode: 0o600 });
      assert.equal(launch(2, overrides), reason);
      if (fixture !== null) assert.equal(await readFile("control.json", "utf8"), contents);
      else assert.ok(!existsSync("control.json"));
      assert.deepEqual(await readHashes(), hashes);
      assert.equal(await rpc.getTransactionCount(sender, "pending"), baseline.nonce + costs.length);
      console.log("Refused", reason);
    }

    // An empty journal with a saved intent is not the same as a fresh payment.
    await refuse("missing journal", {}, null);
    await refuse("invalid journal", {}, "[");
    await writeFile("control.json", "[]");
    stage = "exit after saving intent";
    launch(76);
    const savedIntent = await readFile("control.hash", "utf8");
    assert.match(savedIntent, /^0x[0-9a-f]{64}$/i);
    await refuse("approval outcome unknown");
    await refuse("changed intent", { recipient: sender });
    assert.equal(await readFile("control.hash", "utf8"), savedIntent);
    assert.equal(await token.allowance(sender, processor), 0n);
    assert.equal(await rpc.getBalance(sender), baseline.balance);

    if (broadcast) {
      // A checkpoint alone is not proof of a broadcast. The nonce is still unused.
      stage = "checkpoint without a mined transaction";
      const checkpoint = JSON.stringify({
        first: await rpc.getBlockNumber(), nonce: baseline.nonce, call: "0x" + "0".repeat(64),
      });
      await writeFile("control.pending", checkpoint, { mode: 0o600 });
      assert.equal(launch(2, {}, "guard"), "unexpected account nonce");
      assert.equal(await readFile("control.pending", "utf8"), checkpoint);
      assert.equal(await rpc.getTransactionCount(sender, "pending"), baseline.nonce);
      await unlink("control.pending");
      console.log("Refused unexpected account nonce");
    }

    async function loseAndRecover(phase) {
      stage = phase + " lost RPC reply";
      assert.equal(launch(77), "");
      assert.deepEqual(await readHashes(), hashes);
      const raw = await readFile("pending.json", "utf8");
      const marker = JSON.parse(raw);
      assert.deepEqual(Object.keys(marker).sort(), ["call", "first", "nonce"]);
      assert.equal(marker.nonce, baseline.nonce + hashes.length);
      assert.equal(await rpc.getTransactionCount(sender, "latest"), marker.nonce + 1);
      log(phase + " reply lost", { saved: hashes.length, nonce: marker.nonce, first: marker.first });

      async function guard(reason, modified, overrides = {}, action = "guard") {
        stage = phase + " checkpoint: " + reason;
        const copy = JSON.stringify(modified);
        await writeFile("control.json", JSON.stringify(hashes));
        if (modified) await writeFile("control.pending", copy, { mode: 0o600 });
        assert.equal(launch(2, overrides, action), reason);
        assert.deepEqual(JSON.parse(await readFile("control.json", "utf8")), hashes);
        if (modified) {
          assert.equal(await readFile("control.pending", "utf8"), copy);
          await unlink("control.pending");
        }
        assert.equal(await readFile("pending.json", "utf8"), raw);
        assert.deepEqual(await readHashes(), hashes);
        assert.equal(await rpc.getTransactionCount(sender, "pending"), marker.nonce + 1);
        console.log("Refused", reason);
      }
      await guard("unresolved broadcast", marker, {}, "control");
      await guard("changed intent", marker, { invoice: invoice + "-other" });
      await guard("unexpected call", { ...marker, call: "0x" + "0".repeat(64) });
      if (!hashes.length) {
        await guard("missing checkpoint");
        await guard("invalid checkpoint", { ...marker, nonce: marker.nonce + 1 });
        await guard("unknown block range", { ...marker, first: Number.MAX_SAFE_INTEGER });
      }

      stage = phase + " lookup by sender and nonce";
      assert.equal(launch(79), "");
      const recorded = await readHashes();
      assert.equal(recorded.length, hashes.length + 1);
      assert.equal(await readFile("pending.json", "utf8"), raw);
      stage = phase + " restart before checkpoint cleanup";
      assert.equal(launch(78), "");
      assert.deepEqual(await readHashes(), recorded);
      assert.ok(!existsSync("pending.json"));
      assert.equal(await rpc.getTransactionCount(sender, "latest"), marker.nonce + 1);
      assert.equal(await readFile("intent.hash", "utf8"), savedIntent);
    }

    for (const phase of ["approval", "deposit", "transfer"]) {
      stage = phase + " client exit";
      if (broadcast) await loseAndRecover(phase);
      else launch(75);
      const saved = await readHashes();
      assert.equal(saved.length, hashes.length + 1);
      assert.deepEqual(saved.slice(0, -1), hashes);
      const hash = saved.at(-1);
      assert.match(hash, /^0x[0-9a-f]{64}$/i);
      assert.ok(!hashes.includes(hash));
      hashes.push(hash);
      const tx = await rpc.waitForTransaction(hash, 1, 45_000);
      assert.equal(tx.status, 1);
      assert.equal(tx.from, sender);
      assert.ok(tx.fee > 0n);
      costs.push(tx);
      log(phase + " client stopped", { hash, gas: tx.fee, saved: hashes.length });
      if (phase === "approval") {
        assert.equal(await token.allowance(sender, processor), deposit);
        assert.equal(await token.balanceOf(sender), supply);
        assert.equal(await endpoint.appCustody(app, usdc), 0n);
        assert.equal(baseline.balance - await rpc.getBalance(sender), tx.fee);
        await refuse("unexpected approval", { usdc: recipient });
        await refuse("unexpected sender or nonce", { nonce: baseline.nonce + 1 });
        await refuse("stale journal", {}, []);
        await refuse("missing receipt", {}, ["0x" + "0".repeat(64)]);
        continue;
      }
      const events = await endpoint.queryFilter(
        endpoint.filters.RequestSubmitted(app, null, sender), tx.blockNumber, tx.blockNumber,
      );
      const matches = events.filter(e => e.transactionHash === hash);
      assert.equal(matches.length, 1);
      const request = { requestId: matches[0].args.id, transactionReceipt: tx };
      requests.push(request);
      await waitForSuccess(payer, request);
      await verify(phase + " settled with client stopped", requests.length);
      if (phase === "deposit") {
        await refuse("unexpected request", { app: app + 1n });
        await refuse("changed intent", { recipient: sender });
        await refuse("changed intent", { payment: payment + 1n });
        await refuse("changed intent", { invoice: invoice + "-other" });
        await refuse("stale journal", {}, hashes.slice(0, 1));
        await refuse("invalid journal", {}, [hashes[0], hashes[0]]);
      }
    }
    await refuse("stale journal", {}, hashes.slice(0, 2));
    const ids = requests.map(r => r.requestId);
    assert.equal(new Set(ids).size, 2);
    stage = "restart after transfer";
    assert.deepEqual(JSON.parse(launch(0)), ids);
    assert.deepEqual(await readHashes(), hashes);
    await verify("transfer recovered", 2);
    stage = "claim fee refunds";
    claim = await mined(await payer.claim(ETH_TOKEN, sender));
    costs.push(claim);
    stage = "read-only restart after refund";
    assert.deepEqual(JSON.parse(launch(0)), ids);
    assert.deepEqual(await readHashes(), hashes);
    await verify("after refund and repeated restart", 2);
    log("PASS USDC " + mode + " recovery",
      { processes: pids.size, fees, claimGas: claim.fee, transactions: costs.length });
    return;
  }

  const phases = ["deposit", "transfer"];
  const polls = [0, 0];
  if (rpcRecovery || preparation) {
    const { disconnectReads } = await import("./rpc_disconnect.mjs");
    disconnect = await disconnectReads(alice, auth, endpoint, preparation);
  }
  if (hashRecovery) {
    const { disconnectReceipts } = await import("./receipt_disconnect.mjs");
    disconnect = await disconnectReceipts(alice, auth, processor);
  }
  const reader = preparation ? payer : disconnect?.reader ?? payer;
  const wallet = disconnect?.wallet ?? payer;
  const observe = disconnect?.observe ?? mined;
  const client = {
    async approveToken(address, amount) {
      stage = "approve";
      assert.equal(costs.length, 0);
      assert.equal(address, usdc);
      assert.equal(amount, deposit);
      const tx = await wallet.approveToken(address, amount);
      costs.push(await observe(tx));
      assert.equal(await token.allowance(sender, processor), deposit);
      log("approval", { hash: tx.hash, gas: costs[0].fee });
      return tx;
    },
    encryptForTee(data) {
      stage = "prepare transfer";
      return (preparation ? disconnect.reader : payer).encryptForTee(data);
    },
    // Earlier guides wait for the ID inside the SDK. Newer ones retain the transaction.
    async submitRequestAndWaitForRequestId(...args) {
      await client.submitRequest(...args);
      return requests.at(-1);
    },
    async submitRequest(...args) {
      const index = requests.length;
      assert.ok(index < 2, "unexpected resubmission");
      if (index === 1) await verify("deposit recovered", 1);
      const phase = phases[index];
      stage = phase + " submission";
      assert.equal(args[1], app);
      assert.equal(args[2], RequestType.PROCESS);
      assert.equal(args[4], index ? ETH_TOKEN : usdc);
      assert.equal(args[5], index ? 0n : deposit);
      assert.equal(args[6], budget);
      if (!disconnect) await checkpoint(phase + ".ready", phase + ".submit");
      const response = await wallet.submitRequest(...args);
      const tx = await observe(response);
      const events = await endpoint.queryFilter(endpoint.filters.RequestSubmitted(app), tx.blockNumber, tx.blockNumber);
      const matches = events.filter(event => event.transactionHash === response.hash);
      assert.equal(matches.length, 1);
      const receipt = { requestId: matches[0].args.id, transactionReceipt: tx };
      assert.equal((await rpc.getTransaction(tx.hash)).value, budget);
      assert.match(receipt.requestId, /^0x[0-9a-f]{64}$/i);
      assert.notEqual(receipt.requestId, requests[0]?.requestId);
      requests.push(receipt);
      costs.push(tx);
      log(phase, { id: receipt.requestId, hash: tx.hash, gas: tx.fee });
      stage = phase + " polling";
      return response;
    },
    async getRequestCompletedEvent(id, upper, lower) {
      const i = requests.findIndex(r => r.requestId === id);
      assert.notEqual(i, -1);
      assert.equal(upper, undefined);
      assert.equal(lower, requests[i].transactionReceipt.blockNumber);
      polls[i]++;
      const event = await reader.getRequestCompletedEvent(id, upper, lower);
      if (event) {
        assert.equal(event.requestId, id);
        assert.equal(event.applicationId, app);
        log(phases[i] + " completion", { id, status: event.status, code: event.errorCode, fee: event.applicationFees });
        assert.equal(event.status, 0n);
        assert.equal(event.applicationFees, fees[i]);
      }
      return event;
    },
  };

  let run = () => payWithTestUsdc(client, app, recipient, usdc, budget);
  const stages = preparation ? ["transfer"] : hashRecovery ? ["approval", ...phases] : phases;
  for (const [i, phase] of stages.entries()) {
    let interrupted;
    try {
      await run();
    } catch (error) {
      interrupted = error;
    }
    assert.ok(interrupted, "payment completed without the expected interruption");
    assert.equal(interrupted.stage, phase);
    if (hashRecovery) {
      stage = phase + " receipt lost";
      assert.equal(costs.length, i + 1);
      assert.equal(requests.length, i);
      disconnect.checkLoss(interrupted, costs);
      if (i === 0) {
        assert.equal(await token.allowance(sender, processor), deposit);
        assert.equal(await token.balanceOf(sender), supply);
        assert.equal(await endpoint.appCustody(app, usdc), 0n);
        assert.equal(await rpc.getTransactionCount(sender, "pending"), baseline.nonce + 1);
        assert.equal(baseline.balance - await rpc.getBalance(sender), costs[0].fee);
      } else {
        assert.equal(polls[i - 1], 0, "guide polled before recovering the receipt");
        // Let the chain settle independently while the guide is still interrupted.
        await waitForSuccess(payer, requests[i - 1]);
        await verify(phase + " settled before receipt recovery", i);
      }
      log(phase + " receipt dropped", { hash: interrupted.hash, block: costs[i].blockNumber });
      run = interrupted.resume;
      continue;
    }
    assert.equal(interrupted.receipt.requestId, requests[i].requestId);
    assert.equal(interrupted.receipt.transactionReceipt.hash, requests[i].transactionReceipt.hash);
    assert.equal(interrupted.receipt.transactionReceipt.blockNumber, requests[i].transactionReceipt.blockNumber);
    assert.equal(requests.length, i + 1);
    assert.equal(costs.length, i + 2);
    if (preparation) {
      stage = "TEE key response lost";
      disconnect.checkPreparation(interrupted);
      assert.ok(polls[0] > 0);
      assert.equal(polls[1], 0);
      await verify("deposit settled before transfer preparation retry", 1);
    } else if (rpcRecovery) {
      const hash = disconnect.checkInterruption(interrupted, requests[i], i + 1);
      log(phase + " RPC response dropped", { id: requests[i].requestId, completion: hash });
      // Anvil has already settled the request. Check it before resuming the guide.
      await verify(phase + " settled before resume", i + 1);
    } else {
      assert.ok(interrupted instanceof PaymentTimeout);
      assert.equal(polls[i], 60);
      await verify(phase + " timed out", i);
      await checkpoint(phase + ".timeout", phase + ".resume");
    }
    run = interrupted.resume;
  }
  // Two callers retrying the failed key read must share a single transfer.
  const [confirmed, concurrent] = await Promise.all(preparation ? [run(), run()] : [run()]);
  if (preparation) assert.deepEqual({ ...concurrent }, { ...confirmed });
  assert.equal(confirmed.requestId, requests[1].requestId);
  assert.equal(confirmed.applicationId, app);
  assert.equal(confirmed.status, 0n);
  assert.equal(confirmed.applicationFees, fees[1]);
  const original = { ...confirmed };
  const minimumPolls = rpcRecovery ? 2 : disconnect ? 1 : 61;
  assert.ok(polls.every(n => n >= minimumPolls));
  disconnect?.checkDelivery(hashRecovery ? costs : requests);
  await verify("transfer recovered", 2);
  stage = "claim fee refunds";
  claim = await mined(await payer.claim(ETH_TOKEN, sender));
  costs.push(claim);
  // A second observation after the refund cannot submit anything or charge another fee.
  const repeated = await run();
  assert.deepEqual({ ...repeated }, original);
  assert.equal(costs.length, 4);
  await verify("after refund and repeated resume", 2);
  disconnect?.checkDelivery(hashRecovery ? costs : requests);
  const label = { hash: "hash ", rpc: "RPC ", preparation: "preparation " }[mode] ?? "";
  log(`PASS USDC ${label}recovery`,
    { polls, fees, claimGas: claim.fee, transactions: costs.length });
}

try {
  await main();
} catch (error) {
  // Never emit wallet material, raw RPC responses or request payloads.
  const location = error.stack?.match(/(?:usdc_recovery|nova_client|rpc_disconnect|receipt_disconnect)\.mjs:\d+:\d+/)?.[0];
  console.error("FAIL", stage, error.code ?? error.name, location);
  process.exitCode = 1;
} finally {
  await disconnect?.close();
  rpc.destroy();
}
