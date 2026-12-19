# Mixer callback integration test

This test compiles the Go and Solidity examples in the [trigger guide](../../docs/4_trigger-contract-app.md) and runs them with Vela's Manager, Executor, WASM runtime and ProcessorEndpoint on an in-memory Ethereum chain. No wallet configuration, live RPC endpoint, Docker services or test funds are required.

## Run from the Starter Kit root

Use Linux amd64 or WSL with Git, Python 3.9+, Go 1.24.13, a C compiler for CGO, TinyGo 0.39.0, Node.js 20 and npm 10 on PATH. The first run needs network access to retrieve source and dependencies. The npm lockfile pins solc 0.8.30 and OpenZeppelin Contracts 5.6.1.

```sh
python3 tests/mixer/run.py
```

The runner fetches [Vela v0.4.0 at 8df6878](https://github.com/HorizenOfficial/vela/commit/8df687892b1e4a4f80f55ed95b8ddf793858f6f3) into a temporary directory. The guide and Vela both use `vela-common-go v0.4.0`. The runner places the Go test next to Vela's own trigger tests to reuse their deployment, account and encrypted event helpers. Build products and test state stay outside the Starter Kit checkout. Go and npm may populate their normal caches.

To use an existing Vela clone containing that commit, run `python3 tests/mixer/run.py --vela /path/to/vela`. The runner reads the pinned commit and leaves that clone untouched.

## What must happen

Each case starts with a fresh deployment, a registered account and a deposit of 10,000 wei. The Mixer locks 100 wei and sends them to the trigger. All amounts in the table are in wei.

| Target | Outcome | Recipient increase | Refund | Private balance | App custody |
|---|---|---:|---:|---:|---:|
| Ordinary account | success | 100 | 0 | 9,900 | 9,900 |
| Receiver returns 40 | success | 60 | 40 | 9,940 | 9,940 |
| Receiver reverts | failure | 0 | 100 | 10,000 | 10,000 |

The [receiver](Receiver.sol) accepts an empty call and rejects nonempty calldata. A target revert must still complete the trusted callback and restore the entire locked amount.

The test waits for `TRUSTPROCESS`, links it to the preceding state root and matches the encrypted outcome to the original lock ID. It checks the owner's reported balance against on-chain custody, verifies the recipient's balance change and requires the trigger to retain zero ETH. Each case must have exactly one callback, no further app events or withdrawals and an empty trigger queue.

The command exits with a nonzero status on a build or test failure, a missing scenario or a change to the expected snippet structure. A successful run ends with `PASS: Mixer payment, partial refund and target revert`.
