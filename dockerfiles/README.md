This folder contains an example docker compose to be used for debug/demo.<br>
It starts a dev chain using [Foundry Anvil](https://getfoundry.sh/anvil/overview), automatically deploys the smart contracts, and runs all the components of Vela CCE locally.

#### Limitations of this dev enviroment:

- the TEE is only emulated (no real AWS Nitro Enclave is used, just a separate process)
- based on Vela 0.3.0 tag

## Instructions:

1) Create an .env file. For local development you can copy the ready-made dev defaults:

    ```
    cp .env.dev .env
    ```

2) Start the environment with:

    ```
    docker compose up
    ```

    Services start in parallel. In another terminal in `dockerfiles/`, run `docker compose ps --all`. Wait for `deployer` and `subgraph-deployer` to exit with code 0 and for `executor`, `manager` and `authorityservice` to be running. Use `docker compose logs manager` to confirm that the Manager completed its handshake with the Executor.

## Additional info:

- the manager database and chain data are persisted in docker volumes (`vela-skit-manager-data` for the DB, `vela-skit-chain-data` for chain data).<br>
  To start from scratch, delete the volumes.
- deployed contract addresses are stored in the `vela-skit-deploy-data` volume. The deployer checks this on startup and skips deployment if contracts are already present on the chain.
- deanonymization reports are stored in `vela-skit-manager-reports`; the authority service shares this reports volume so it can read the same outputs.
- centralized logs are stored in `vela-skit-logs`.
- to connect to the chain from Metamask, use the following parameters:
   - rpc url: http://localhost:8545
   - chainid: 31337


## Restarting and volume management

- **Restart without deleting volumes**: the deployer detects existing contracts and skips deployment. Fast restart.
- **Chain data deleted** (`docker volume rm dockerfiles_vela-skit-chain-data`): the deployer detects contracts are missing from the chain and redeploys.
- **Deploy data deleted** (`docker volume rm dockerfiles_vela-skit-deploy-data`) — The deployer redeploys the contracts. If you keep the chain volume, Anvil retains the deployer’s nonce, so contract addresses can change.
- **Contracts modified**: rebuild the deployer image, delete both volumes, and restart.
- **Upgrading from a previous Vela version**: run `docker compose down -v` before `docker compose up`. Otherwise the deployer finds the old contracts on the existing chain, skips deployment, and the new Manager and Executor run against the old contracts.

After redeployment, [read the current addresses](#configure-both-wallets) from `/deploy-data/deployed_addresses.env` and update `ProcessorAddress` and `TeeAuthenticatorAddress` in both wallets’ `wallet.conf` files.

If you reset the chain (for example, with `docker compose down -v`), the chain loses the app and its user registrations even if Anvil assigns the same Processor address again. After a chain reset or a change of Processor address, [deploy the app once and register both wallets](#deploy-once-and-register-both-wallets). Use the new `ApplicationID` in both wallets before registering.

## Make a private ETH transfer with Nova

Alice deploys the app and deposits 1 ETH. Bob joins the same app to receive 0.5 ETH. Use only disposable keys on the local Anvil chain.

### Configure both wallets

From `dockerfiles/`, run the following command to read the current contract addresses.

```bash
docker compose exec -T manager grep -E '^CHAIN_(PROCESSOR|TEEAUTHENTICATOR)_ADDRESS=' /deploy-data/deployed_addresses.env
```

Download `novaw-linux`, `payment_app.wasm` and `wallet.conf.template` from [Nova v0.3.0](https://github.com/HorizenOfficial/vela-nova/releases/tag/v0.3.0) into a fresh directory outside the repository. Run the remaining commands from that directory in Bash. The wallet reads `wallet.conf` from its working directory, even for `generatekeys`.

```bash
umask 077
chmod +x novaw-linux
mkdir alice bob
for wallet in alice bob; do
  cp novaw-linux "$wallet/"
  cp wallet.conf.template "$wallet/wallet.conf"
  echo "Generating keys for $wallet"
  (cd "$wallet" && ./novaw-linux generatekeys)
done
```

Edit both `alice/wallet.conf` and `bob/wallet.conf`. Replace the two placeholders with the corresponding addresses printed by the Manager command above.

```properties
rpcUrl=http://localhost:8545
ProcessorAddress=<CHAIN_PROCESSOR_ADDRESS>
TeeAuthenticatorAddress=<CHAIN_TEEAUTHENTICATOR_ADDRESS>
AuthorityServiceURL=http://localhost:8081
SubgraphURL=http://localhost:8000/subgraphs/name/hcce
```

- Set each wallet's `keyP521` to its own `P521` output. Leave `ApplicationID` blank for now.
- For Alice's `keySecp256k1`, use the local `DEPLOYER_PRIVATE_KEY` from `dockerfiles/.env.dev`. This account has `DEPLOYER_ROLE`.
- For Bob's `keySecp256k1`, use a different prefunded Anvil account. Both wallets need public ETH for gas and fees. The new `secp` keys printed by `generatekeys` have no funds by default.

Enter private keys as hex without the `0x` prefix. Keep the output and configuration files private.

### Deploy once and register both wallets

```bash
(cd alice && ./novaw-linux deployapp --wasm "$PWD/../payment_app.wasm" --max-value-fee "100 wei")
```

The wallet uploads the WASM to the Authority Service (`POST /deploy/upload`) and submits an on-chain deploy request. The Manager forwards the artifact to the Executor. The TEE verifies the WASM fingerprint against the on-chain descriptor before loading the module.

Wait for `Deploy app completed successfully`. Copy only the resulting `ApplicationID` value from `alice/wallet.conf` into `bob/wallet.conf`. Each deployment derives a new ID from its request ID, so Bob must join Alice's deployment.

```bash
(cd alice && ./novaw-linux registeruser)
(cd bob && ./novaw-linux registeruser)
```

Check for `Public key registered successfully` from each wallet before continuing. Nova v0.3.0 can print an error and still exit with code 0.

### Deposit and transfer

```bash
(cd alice && ./novaw-linux getpublicbalance)
(cd alice && ./novaw-linux deposit --amount "1 ETH")
(cd alice && ./novaw-linux getprivatebalance)
```

Once Alice's private balance is `1 ETH`, use Bob's public address as the recipient:

```bash
BOB_ADDRESS=$(cd bob && ./novaw-linux getaddress)
(cd alice && ./novaw-linux privatetransfer --to "$BOB_ADDRESS" --amount "0.5 ETH")
(cd alice && ./novaw-linux getprivatebalance)
(cd bob && ./novaw-linux getprivatebalance)
```

After `Private transfer completed successfully`, both private balances should read `0.5 ETH`. Bob receives the funds inside the app.

### Other deployment options

- To pass constructor parameters to `deployapp`, use either `--allowed-tokens` for ERC-20 symbols or addresses, or `--deploy-payload` for a JSON payload. These options are mutually exclusive.
- To use a different deployer, have the admin grant it `DEPLOYER_ROLE` with `contracts/scripts/management/addAllowedDeployer.ts`.

### Other useful repositories to look into:

- https://github.com/HorizenOfficial/vela-common-ts <br>
*(look for 0.3.0 tag for a compatible version with this dev enviroment)*

    TypeScript library for interacting with Vela CCE (Confidential Computing Environment) smart contracts.<br>
    Provides P-521 ECDH encryption and a blockchain client optimized for browser applications.









