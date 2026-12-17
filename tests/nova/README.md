# Nova payment integration test

Run this from the Starter Kit root to verify a deposit, a private transfer between two wallets, a withdrawal and the final public payout.

## Before the first run

Use Python 3.9 or later (standard library only), a local Linux amd64 Docker engine and Docker Compose with support for `!reset`. Keep the checked-in `dockerfiles/.env.dev` defaults. The test needs the Starter Kit subnet `10.10.40.0/24` to be free. Run one copy at a time.

Put `novaw-linux`, `payment_app.wasm` and `wallet.conf.template` from [Nova v0.3.0](https://github.com/HorizenOfficial/vela-nova/releases/tag/v0.3.0) in a single directory, shown below as `../nova-artifacts`. The runner checks each file against its SHA-256 digest before starting services.

If the images are missing, preload them once.

```sh
docker compose --env-file dockerfiles/.env.dev -f dockerfiles/docker-compose.yml -f tests/nova/compose.yaml pull
```

## Run

```sh
python tests/nova/run.py ../nova-artifacts
```

The test starts a new Compose project using cached images, internal networks and TCP. It publishes no ports and uses no host devices. Wallet files stay in a temporary filesystem. No personal wallet is needed.

The runner reads the deployed contract addresses and verifies Anvil chain 31337, the default account and contract code. Alice uses the default Anvil account to deploy a fresh app. The runner generates Bob's wallet and funds it locally with 1 test ETH via `anvil_setBalance` for transactions. Both users register with the same app.

| Action | Alice's private ETH | Bob's private ETH |
| --- | ---: | ---: |
| Alice deposits 1 ETH | 1 | 0 |
| Alice sends Bob 0.6 ETH | 0.4 | 0.6 |
| Bob withdraws 0.4 ETH to his own address | 0.4 | 0.2 |
| Bob claims the pending funds | 0.4 | 0.2 |

For each deposit, transfer and withdrawal, the test matches the new submission ID with a successful completion and a user event. Nova v0.3.0 can exit with code 0 on failure, so each command must also report its expected result.

Bob's pending balance must increase by the withdrawal plus any unused portion of the 100 wei request fee. The test checks the claim receipt and verifies that the public balance increase plus gas equals the entire pending amount, including earlier fee refunds. Pending claims must then be zero. A second claim must report that there is nothing to claim.

A successful run ends with `PASS: Nova deposit -> private transfer -> withdrawal -> claim` and exit code 0. Startup is limited to 180 seconds and the wallet test to 300 seconds. On success or failure, the runner takes down its own project and checks for remaining containers, networks and volumes. If Docker becomes unavailable during cleanup, use the printed project name to identify the resources before removing them.

## Check the failure path

```sh
python tests/nova/run.py ../nova-artifacts --stop-authority
```

This stops only the test project's authority service. Expect `authorityservice:8081 did not become ready`, cleanup and exit code 1.
