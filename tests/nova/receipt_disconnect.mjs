// Drop a mined receipt before the guide sees it. Only the payment wallet's
// eth_getTransactionReceipt requests pass through this loopback socket.
import assert from "node:assert/strict";
import { createServer } from "node:http";
import { JsonRpcProvider } from "ethers";
import { VelaClient } from "@horizen/vela-common-ts";
import { ReceiptInterrupted } from "./payments.js";
import { rpc } from "./nova_client.mjs";

export async function disconnectReceipts(wallet, auth, processor) {
  const expected = new Map();
  const dropped = new Set();
  const delivered = new Set();
  let failure;

  const server = createServer(async (request, response) => {
    try {
      const chunks = [];
      for await (const chunk of request) chunks.push(chunk);
      const { method, id, params } = JSON.parse(Buffer.concat(chunks).toString());
      assert.equal(method, "eth_getTransactionReceipt");
      const [hash] = params;
      assert.ok(expected.has(hash), "unexpected transaction hash");
      const receipt = await rpc.send(method, [hash]);
      assert.equal(receipt.transactionHash, hash);
      assert.equal(receipt.blockHash, expected.get(hash));
      assert.equal(receipt.status, "0x1");
      if (!dropped.has(hash)) {
        dropped.add(hash);
        request.socket.destroy();
        return;
      }
      delivered.add(hash);
      response.writeHead(200, { "Content-Type": "application/json" });
      response.end(JSON.stringify({ jsonrpc: "2.0", id, result: receipt }));
    } catch (error) {
      failure = error;
      response.writeHead(500).end();
    }
  });
  await new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", resolve);
  });

  class PaymentProvider extends JsonRpcProvider {
    send(method, params) {
      if (method === "eth_getTransactionReceipt") return super.send(method, params);
      return rpc.send(method, params);
    }
  }
  const provider = new PaymentProvider(`http://127.0.0.1:${server.address().port}`, 31337, {
    staticNetwork: true, cacheTimeout: -1, batchMaxCount: 1,
  });
  return {
    wallet: new VelaClient(wallet.connect(provider), false, auth, processor),

    async observe(tx) {
      if (failure) throw failure;
      assert.equal(tx.provider, provider);
      assert.deepEqual([...delivered], [...expected.keys()], "sent before recovering the previous receipt");
      assert.ok(!expected.has(tx.hash));
      // Establish the mined block on a separate connection. Do not call
      // tx.wait() here. The guide must be the first consumer of that path.
      const receipt = await rpc.waitForTransaction(tx.hash, 1, 30_000);
      assert.equal(receipt.hash, tx.hash);
      assert.equal(receipt.status, 1);
      assert.ok(receipt.fee > 0n);
      expected.set(tx.hash, receipt.blockHash);
      return receipt;
    },

    checkLoss(error, costs) {
      if (failure) throw failure;
      const hashes = costs.map(tx => tx.hash);
      assert.ok(error instanceof ReceiptInterrupted);
      assert.ok(error.cause);
      assert.equal(error.hash, hashes.at(-1));
      assert.equal(error.receipt, undefined);
      assert.equal(error.requestId, undefined);
      assert.deepEqual([...dropped], hashes);
      assert.deepEqual([...delivered], hashes.slice(0, -1));
    },

    checkDelivery(costs) {
      if (failure) throw failure;
      const hashes = costs.slice(0, 3).map(tx => tx.hash);
      assert.equal(new Set(hashes).size, 3);
      assert.deepEqual([...dropped], hashes);
      assert.deepEqual([...delivered], hashes);
    },

    async close() {
      provider.destroy();
      await new Promise(resolve => server.close(resolve));
    },
  };
}
