// Local Anvil only. Disconnect the sending client after the node has accepted
// the request. A separate process must find the transaction from public blocks.
import assert from "node:assert/strict";
import { writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { JsonRpcProvider, getAddress, id, isHexString } from "ethers";
import { VelaClient } from "@horizen/vela-common-ts";
import { rpc } from "./nova_client.mjs";

function callFingerprint(tx) {
  // Bind the exact encrypted payload as well as the target and native value.
  return id(JSON.stringify([getAddress(tx.to), BigInt(tx.value ?? 0).toString(), tx.data.toLowerCase()]));
}

export async function loseReply(intent, nonce, send) {
  const { sender, auth, processor } = intent;
  let failure;
  let accepted = false;
  let sends = 0;
  const server = createServer(async (req, res) => {
    try {
      const body = [];
      for await (const part of req) body.push(part);
      const { id, method, params } = JSON.parse(Buffer.concat(body).toString());
      if (method === "eth_sendTransaction") {
        assert.equal(++sends, 1);
        const [tx] = params;
        assert.equal(getAddress(tx.from), sender);
        assert.equal(getAddress(tx.to), nonce === intent.nonce ? intent.usdc : processor);
        if (tx.nonce != null) assert.equal(Number(tx.nonce), nonce);
        assert.equal(await rpc.getTransactionCount(sender, "pending"), nonce);
        const first = await rpc.getBlockNumber() + 1;
        // Checkpoint before forwarding. Never return or journal the RPC result.
        writeFileSync("pending.json", JSON.stringify({ first, nonce, call: callFingerprint(tx) }),
          { mode: 0o600, flag: "wx" });
        assert.ok(isHexString(await rpc.send(method, params), 32));
        accepted = true;
        req.socket.destroy();
        return;
      }
      assert.ok(["eth_accounts", "eth_chainId", "eth_blockNumber", "eth_estimateGas", "eth_call",
        "eth_getTransactionCount", "eth_getBlockByNumber", "eth_gasPrice", "eth_maxPriorityFeePerGas"].includes(method));
      const result = await rpc.send(method, params);
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ jsonrpc: "2.0", id, result }));
    } catch (error) {
      failure = error;
      res.writeHead(500).end();
    }
  });
  await new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", resolve);
  });
  const provider = new JsonRpcProvider("http://127.0.0.1:" + server.address().port, 31337, {
    staticNetwork: true, batchMaxCount: 1, cacheTimeout: -1,
  });
  try {
    const signer = await provider.getSigner(sender);
    await assert.rejects(() => send(new VelaClient(signer, false, auth, processor)));
    if (failure) throw failure;
    assert.equal(sends, 1);
    assert.ok(accepted);
  } finally {
    provider.destroy();
    server.close();
  }
}

// This bounded search is deliberately for the isolated, automining test chain.
// A missing or replaced transaction must never be a reason to broadcast again.
export async function findAccepted(marker, sender, nonce, requireMatch) {
  requireMatch(marker && marker.nonce === nonce && Number.isSafeInteger(marker.first) &&
    marker.first > 0 && isHexString(marker.call, 32), "invalid checkpoint");
  const last = await rpc.getBlockNumber();
  requireMatch(last >= marker.first && last - marker.first < 64, "unknown block range");
  for (const tag of ["latest", "pending"]) {
    requireMatch(await rpc.getTransactionCount(sender, tag) === nonce + 1, "unexpected account nonce");
  }
  const matches = [];
  for (let height = marker.first; height <= last; height++) {
    const block = await rpc.send("eth_getBlockByNumber", ["0x" + height.toString(16), true]);
    requireMatch(block && Number(block.number) === height, "missing block");
    for (const tx of block.transactions) {
      if (getAddress(tx.from) === sender && Number(tx.nonce) === nonce) matches.push(tx);
    }
  }
  requireMatch(matches.length === 1, "no unique transaction");
  const [tx] = matches;
  requireMatch(tx.to && callFingerprint({ ...tx, data: tx.input }) === marker.call, "unexpected call");
  return tx.hash;
}
