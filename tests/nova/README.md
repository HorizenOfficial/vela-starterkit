# Nova deposit smoke test

Run this from the Starter Kit root to check the full local payment flow, including the private balance read from the wallet after a deposit.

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

The test starts a new Compose project using cached images, internal networks and TCP. It publishes no ports and uses no host devices. The wallet runs in a temporary filesystem with the default Anvil account. No personal wallet is needed.

The runner reads the deployed contract addresses, verifies Anvil chain 31337 and checks the account and contract code. It deploys the app, registers the user and deposits 1 test ETH into a fresh application. It matches the new request ID with a successful completion and a user event, then checks that the private balance changed from zero to 1 ETH. Nova v0.3.0 can return exit code 0 on failure, so each command must also report the expected result.

A successful run ends with `PASS: Nova deposit` and exit code 0. Startup is limited to 180 seconds and the wallet test to 300 seconds. On success or failure, the runner takes down its own project and checks for remaining containers, networks and volumes. If Docker becomes unavailable during cleanup, use the printed project name to identify the resources before removing them.

## Check the failure path

```sh
python tests/nova/run.py ../nova-artifacts --stop-authority
```

This stops only the test project's authority service. Expect `authorityservice:8081 did not become ready`, cleanup and exit code 1.
