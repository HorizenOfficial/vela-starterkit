// Shared setup for the TypeScript guide tests in a disposable Compose project.
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { JsonRpcProvider } from "ethers";

export const rpc = new JsonRpcProvider("http://chain:8545", 31337, { cacheTimeout: -1 });
rpc.pollingInterval = 250;

export async function localAdmin() {
  assert.equal((await rpc.getNetwork()).chainId, 31337n);
  assert.match(await rpc.send("web3_clientVersion", []), /anvil/i);
  return rpc.getSigner(0);
}

export async function upload() {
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
