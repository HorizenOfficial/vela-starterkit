// Lose the first matching completion response or the first TEE key read.
// Only the SDK's read path uses this loopback server. Transactions and
// independent balance checks continue to use the original Anvil provider.
import assert from "node:assert/strict";
import { createServer } from "node:http";
import { JsonRpcProvider, getAddress, id as keccakId } from "ethers";
import { VelaClient } from "@horizen/vela-common-ts";
import * as payments from "./payments.js";
import { rpc } from "./nova_client.mjs";

export async function disconnectReads(signer, auth, endpoint, preparation) {
  const keyCall = keccakId("getPubSecp521r1()").slice(0, 10);
  let keyResponse;
  let reads = 0;
  const topic = endpoint.interface.getEvent("RequestCompleted").topicHash;
  const lost = new Map();
  const delivered = new Set();
  let failure;
  const server = createServer(async (req, res) => {
    try {
      const body = [];
      for await (const part of req) body.push(part);
      const { id, method, params } = JSON.parse(Buffer.concat(body).toString());
      if (preparation) {
        assert.equal(method, "eth_call");
        const [call] = params;
        assert.equal(getAddress(call.to), getAddress(auth));
        assert.equal(call.data, keyCall);
        const result = await rpc.send(method, params);
        assert.match(result, /^0x[0-9a-f]+$/i);
        if (++reads === 1) {
          keyResponse = result;
          req.socket.destroy();
          return;
        }
        assert.equal(result, keyResponse);
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ jsonrpc: "2.0", id, result }));
        return;
      }
      assert.equal(method, "eth_getLogs");
      const [filter] = params;
      assert.equal(getAddress(filter.address), getAddress(endpoint.target));
      assert.equal(filter.topics[0], topic);
      const requestId = filter.topics[2];
      assert.match(requestId, /^0x[0-9a-f]{64}$/i);

      const logs = await rpc.send("eth_getLogs", params);
      if (logs.length) {
        assert.equal(logs.length, 1);
        const [log] = logs;
        assert.equal(log.topics[2], requestId);
        if (!lost.has(requestId)) {
          lost.set(requestId, log.transactionHash);
          req.socket.destroy();
          return;
        }
        assert.equal(log.transactionHash, lost.get(requestId));
        delivered.add(requestId);
      }
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ jsonrpc: "2.0", id, result: logs }));
    } catch (error) {
      failure = error;
      res.writeHead(500).end();
    }
  });
  await new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", resolve);
  });
  const provider = new JsonRpcProvider(`http://127.0.0.1:${server.address().port}`, 31337, {
    staticNetwork: true, batchMaxCount: 1, cacheTimeout: -1,
  });
  const reader = new VelaClient(signer.connect(provider), false, auth, endpoint.target);
  return {
    reader,
    checkPreparation(error) {
      if (failure) throw failure;
      assert.ok(error instanceof payments.TransferPreparationInterrupted);
      assert.ok(error.cause);
      assert.equal(reads, 1);
      assert.ok(keyResponse);
    },
    checkInterruption(error, receipt, count) {
      if (failure) throw failure;
      assert.ok(error instanceof payments.PaymentInterrupted);
      assert.ok(error.cause);
      assert.equal(lost.size, count);
      assert.ok(lost.has(receipt.requestId));
      assert.ok(!delivered.has(receipt.requestId));
      return lost.get(receipt.requestId);
    },
    checkDelivery(receipts) {
      if (failure) throw failure;
      if (preparation) {
        assert.equal(reads, 2, "expected one failed and one successful key read");
        return;
      }
      const ids = receipts.map(r => r.requestId);
      assert.deepEqual([...lost.keys()], ids);
      assert.deepEqual([...delivered], ids);
    },
    async close() {
      provider.destroy();
      await new Promise(resolve => server.close(resolve));
    },
  };
}
