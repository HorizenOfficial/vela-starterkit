# Deploy the Mixer with Nova and test its callbacks

This test compiles the Go and Solidity examples in the [trigger guide](../../docs/4_trigger-contract-app.md). It runs Nova's wallet code in the test process and uses Vela's Manager, Executor, WASM runtime and ProcessorEndpoint on an in-memory Ethereum chain. No existing wallet, live RPC endpoint, Docker services or test funds are required.

## Run from the Starter Kit root

Use Linux amd64 or WSL with Git, Python 3.9+, Go 1.24.13, a C compiler for CGO, TinyGo 0.39.0, Node.js 20 and npm 10 on PATH. The first run needs network access to retrieve source and dependencies. The npm lockfile pins solc 0.8.30 and OpenZeppelin Contracts 5.6.1.

```sh
python3 tests/mixer/run.py
```

The runner fetches [Vela v0.4.0 at `8df6878`](https://github.com/HorizenOfficial/vela/commit/8df687892b1e4a4f80f55ed95b8ddf793858f6f3) and [Nova at `b4aefc9`](https://github.com/HorizenOfficial/vela-nova/commit/b4aefc99bddffd46168ac8410f48d0ab6f1ac84a) into a temporary directory. The pinned Nova revision supports `deployapp --trigger`. The guide and Vela both use `vela-common-go v0.4.0`.

To read either or both revisions from existing Git clones, supply the corresponding paths. The current branch and uncommitted changes in those clones do not affect the test.

```sh
python3 tests/mixer/run.py --vela /path/to/vela --nova /path/to/vela-nova
```

The runner builds the guide separately, then creates a temporary Go workspace for Vela, Nova's wallet and its WASM module. It places the test alongside Vela's trigger tests to reuse their account and encrypted event helpers. Build products, a fresh wallet configuration and test state stay outside the Starter Kit checkout. Go and npm may populate their normal caches.

## Deployment

Before compiling the WASM module, the runner tests the extracted Go code. Deployment must reject a missing, empty, malformed or zero trigger address without creating state. With a valid address, the runner funds the account and checks that the guide's Step 7 payload produces one withdrawal to that trigger.

Each integration case deploys `MixerTrigger` and passes its address to Nova twice. The `--trigger` flag registers the contract with ProcessorEndpoint. The `triggerContract` field in `--deploy-payload` sets the withdrawal destination in the Mixer.

The test uses the wallet's flag parser and calls `DeployAppCommand.Exec` directly so a confirmation timeout fails the test even if Nova saved the application ID. It checks the ID in the temporary wallet configuration, waits for application state and verifies both directions of the on-chain application and trigger mapping.

## Payments and recovery

The first three cases each deposit 10,000 wei and lock 100 wei. All amounts in the table are in wei.

| Target | Outcome | Recipient increase | Refund | Private balance | App custody |
|---|---|---:|---:|---:|---:|
| Ordinary account | success | 100 | 0 | 9,900 | 9,900 |
| Receiver returns 40 | success | 60 | 40 | 9,940 | 9,940 |
| Receiver reverts | failure | 0 | 100 | 10,000 | 10,000 |

The [receiver](Receiver.sol) accepts an empty call and rejects nonempty calldata. A target revert must still complete the trusted callback and restore the entire locked amount.

The fourth case makes one deposit of 100 wei and reuses the same application and account for three payments.

1. The receiver rejects 100 wei. The callback restores all 100 wei.
2. The receiver accepts 60 wei and returns 40 wei. Only 40 wei remain available.
3. An ordinary account receives those last 40 wei. Both the private balance and app custody reach zero.

For every payment, the test finds the trigger's new `RequestSubmitted` event for that application, waits for the corresponding `TRUSTPROCESS` callback and matches the decrypted outcome to the lock ID. It checks consecutive state roots, the recipient's balance change and the owner's balance against on-chain custody. Each payment must produce exactly one callback, no further app events or withdrawals, zero ETH on the trigger and an empty queue.

The runner fails on a build or test error, a missing scenario or a change to the expected snippet structure. A successful run ends with `PASS: Nova deployment, Mixer payment, partial refund, revert and recovery`.
