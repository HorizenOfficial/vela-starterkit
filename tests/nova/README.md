# Nova payment integration test

Run these tests from the Starter Kit root to verify deposits, private transfers between two wallets, withdrawals and public payouts. Choose ETH (default), mock USDC (`--erc20`), both assets in one app (`--mixed`) or two apps with matching (`--multi-app`) or different (`--allowlists`) token permissions. Use `--reports` to check ETH balances and transaction histories through the Authority Service.

## Before the first run

Use Python 3.9 or later (standard library only), a local Linux amd64 Docker engine and Docker Compose with support for `!reset`. Keep the checked-in `dockerfiles/.env.dev` defaults. The test needs the Starter Kit subnet `10.10.40.0/24` to be free. Run one copy at a time.

Put `novaw-linux`, `payment_app.wasm` and `wallet.conf.template` from [Nova v0.3.0](https://github.com/HorizenOfficial/vela-nova/releases/tag/v0.3.0) in a single directory, shown below as `../nova-artifacts`. The runner checks each file against its SHA-256 digest before starting services.

If the images are missing, preload them once.

```sh
docker compose --env-file dockerfiles/.env.dev -f dockerfiles/docker-compose.yml -f tests/nova/compose.yaml pull
```

## Select the Vela images

By default, the runner uses the Starter Kit's Compose configuration. Pass `--vela-version v0.4.0` or `--vela-version v0.3.0` to select the six Vela service images for a single run. This works with all payment modes. The runner filters shell variables, including `VELA_IMAGE_TAG`, so use the flag even if you set the variable for the image pull.

For example, preload Vela v0.4.0 in a POSIX shell and run the ETH scenario from the Starter Kit root.

```sh
VELA_IMAGE_TAG=v0.4.0 docker compose --env-file dockerfiles/.env.dev -f dockerfiles/docker-compose.yml -f tests/nova/compose.yaml pull
python tests/nova/run.py ../nova-artifacts --vela-version v0.4.0
```

Use the same Nova v0.3.0 release files for both Vela versions. The runner verifies their pinned checksums. For token scenarios, the MockERC20 binding linked below is identical in Vela v0.3.0 and v0.4.0.

## Run

```sh
python tests/nova/run.py ../nova-artifacts
```

The test starts a new Compose project using cached images, internal networks and TCP. It publishes no ports and uses no host devices. Wallet files stay in a temporary filesystem. No personal wallet is needed.

The runner reads the deployed contract addresses and verifies Anvil chain 31337, the default account and contract code. Alice uses the default Anvil account to deploy a fresh app. The runner generates Bob's wallet and funds it locally with 1 test ETH via `anvil_setBalance` for transactions. Both users register with the same app.

| Action | Alice's private ETH | Bob's private ETH |
| --- | ---: | ---: |
| Alice deposits 1 ETH | 1 | 0 |
| Alice attempts a transfer with a 101-byte invoice ID | 1 | 0 |
| Alice sends Bob 0.6 ETH with a 100-byte invoice ID | 0.4 | 0.6 |
| Bob withdraws 0.4 ETH to his own address | 0.4 | 0.2 |
| Bob claims the pending funds | 0.4 | 0.2 |

For each payment, the test compares event counts by request ID before and after the command. Each request must have one submission and one successful completion. A deposit or withdrawal emits one user event. A private transfer emits two, one for each wallet. They share a request ID but must have distinct subgraph event IDs. A missing or duplicate event ID fails the check, as does replacing a previously indexed event. Nova v0.3.0 can exit with code 0 on failure, so each command must also report its expected result.

The default ETH scenario checks the UTF-8 byte limit on `--invoice-id` with the same sender, recipient and transfer amount in both attempts.

- **101 bytes.** Fifty copies of Cyrillic capital Ya (U+042F) followed by ASCII `A` must produce the invoice length error. Alice's transaction count, the app's submitted requests and both wallets' private, public and pending ETH must stay unchanged.
- **100 bytes.** The same ID without the final `A` must succeed. The transfer request must have two user events and exactly one app receipt matching the original UTF-8 bytes, sender, native asset, amount and recipient. Alice pays the 100 wei budget plus gas. Her pending ETH increases by 100 wei minus the indexed application fee. Bob's public and pending ETH stay unchanged.

Bob's pending balance must increase by the withdrawal plus any unused portion of the 100 wei request fee. The test checks the claim receipt and verifies that the public balance increase plus gas equals the entire pending amount, including earlier fee refunds. Pending claims must then be zero. A second claim must report that there is nothing to claim.

A successful run ends with a `PASS` line and exit code 0. Startup is limited to 180 seconds. The wallet timeout is 300 seconds for a single asset, 600 seconds for `--mixed` and 900 seconds for `--reports` or either two-app mode. On success or failure, the runner takes down its own project and checks for remaining containers, networks and volumes. If Docker becomes unavailable during cleanup, use the printed project name to identify the resources before removing them.

## Recover a deposit after a confirmation timeout

This mode requires the wallet from [Nova PR #81](https://github.com/HorizenOfficial/vela-nova/pull/81) or a compatible build that prints a request ID on a polling timeout. Build the Linux amd64 executable from a reviewed Nova checkout. For example, on Linux amd64 with the Go toolchain available, run the following from the Starter Kit root.

```sh
(cd ../vela-nova/wallet && go build -mod=readonly -buildvcs=false -o ../../novaw-recovery .)
EXPECTED_SHA256=$(sha256sum ../novaw-recovery | cut -d ' ' -f 1)
```

Record the expected digest of that build. Pass it as the second argument to `--deposit-recovery`.

```sh
python tests/nova/run.py ../nova-artifacts --vela-version v0.4.0 \
  --deposit-recovery ../novaw-recovery "$EXPECTED_SHA256"
```

The runner verifies all three pinned release files as usual. Only this mode substitutes the separately checked wallet in the test container. It requires a local Docker engine with pause support.

1. Deploy and register on an isolated Anvil chain. Claim setup refunds and check that the starting private balance, custody and pending ETH are zero.
2. Pause this project's manager while leaving the chain and subgraph running. Submit 1 ETH with a 100 wei fee cap once. The CLI must time out after four seconds of polling and print the ID. Match the ID, app and sender to a single submission in the receipt. The processor already holds 1 ETH in custody. The private balance and pending refund must still be zero.
3. Resume the manager and look up that same ID in the subgraph without submitting another deposit. Require one successful completion, one credit, 1 ETH each in the private balance and app custody, and exactly one sender transaction so far. Reconcile the public debit with the deposit, fee cap and receipt gas. Check the fee and success codes against the processor log. With the pinned app and default pricing, 35 fuel units cost 35 wei and the remaining 65 wei become claimable.
4. Claim the unused fee budget, check the exact public payout after gas and verify that a second claim sends no transaction. Read the same request again and check that the credit count and balances remain unchanged.

The submit and recovery stages have separate limits of 60 and 180 seconds. A timeout alone leaves the result unknown. Always check the original request before considering another deposit.

## Check delayed and rejected requests

Use `--confirmations` with the [TypeScript guide containing `waitForSuccess`](https://github.com/HorizenOfficial/vela-starterkit/blob/22f55746197d5c4dd7cb964b89ee58cba63c0655/docs/3_typescript-client.md). The arguments are the Markdown file and the local TypeScript package directory. The runner compiles the payment examples with strict type checking. It sends the resulting module, two browser bundles and the verified payment WASM to a disposable Node container. No host directory is mounted. Only this mode and the USDC recovery modes require Node.

With Node.js, npm and the Nova artifacts available, prepare the dependencies once. These commands use the guide from the linked revision.

```sh
mkdir -p ../nova-guide
git show 22f55746197d5c4dd7cb964b89ee58cba63c0655:docs/3_typescript-client.md > ../nova-guide/guide.md
npm install --prefix ../nova-guide --ignore-scripts typescript@5.9.3 @types/node@22.7.5 @horizen/vela-common-ts@0.2.0 ethers@6.18.0
docker pull node:20-slim
python tests/nova/run.py ../nova-artifacts --vela-version v0.4.0 \
  --confirmations ../nova-guide/guide.md ../nova-guide/node_modules/typescript
```

If the guide revision is missing locally, use a checkout of [Starter Kit #12](https://github.com/HorizenOfficial/vela-starterkit/pull/12) and pass its `docs/3_typescript-client.md` directly. Only use trusted guide and dependency files.

- Submit a deployment with an invalid token address. Check the failed completion (code 10), then deploy the same WASM successfully under a different ID.
- Submit a malformed registration for the new app. Verify the failure (code 7) and unchanged zero ETH custody. A timeout or an error before submission fails the test.
- Register the same wallet with valid data. Simulate an indexing delay by hiding the first two available completions from the guide. Check that the ID stays fixed, the wallet submits once and polling eventually returns the real success event.
- Deposit 1 test ETH. Verify the private balance from the matching user event and check ETH custody on the contract.

Each submission must have a successful transaction receipt and advance the sender's nonce by one. The guide must report failed completions with the same request ID, error code and message as the chain. The Anvil check times out after 45 seconds and the Node test after 650 seconds. Docker allows an additional 30 seconds per step. A timeout identifies the stage and the limit that expired.

## Resume one USDC payment after two timeouts

Use the [guide and local TypeScript dependencies above](#check-delayed-and-rejected-requests) and put the [verified MockERC20 binding](#run-with-mock-usdc) in the artifact directory. This mode needs the guide revision that exports `PaymentTimeout` and its in-memory `resume()` function. It runs on a disposable Anvil chain with a six-decimal test token.

```sh
python tests/nova/run.py ../nova-artifacts --vela-version v0.4.0 \
  --usdc-recovery ../nova-guide/guide.md ../nova-guide/node_modules/typescript
```

The test calls `payWithTestUsdc` once. It pauses only the local Manager just before the deposit and again before the private transfer. Both submissions are mined. The guide makes 60 real completion checks two seconds apart for each pending request. Allow at least four minutes for those two waits plus stack startup and settlement.

After each timeout, the test checks the stage, original receipt and pending state before it resumes the Manager and calls `resume()`. Both continuations run in the same Node process. The example does not persist the continuation across restarts.

| Checkpoint | Alice private USDC | Bob private USDC | App custody USDC | Completed requests |
| --- | ---: | ---: | ---: | ---: |
| Deposit timed out | 0 | 0 | 1.234567 | 0 |
| Deposit recovered | 1.234567 | 0 | 1.234567 | 1 |
| Transfer timed out | 1.234567 | 0 | 1.234567 | 1 |
| Transfer recovered | 0.580246 | 0.654321 | 1.234567 | 2 |

Alice starts with 10 public USDC. One approval and one token transfer into the processor leave 8.765433 public USDC and zero allowance. Bob's public USDC and ETH stay unchanged. The test checks the private events for both wallets and the single receipt for invoice `INV-2025-001`. It verifies each request ID against the on-chain submissions and completions.

The test settles Alice's registration refund before measuring the payment. Each request reserves 100 wei. It checks both application fees, claims the unused ETH and reconciles the public balance against the gas paid for approval, deposit, transfer and claim. A final repeated `resume()` must return the original completion without a new transaction.

## Resume one USDC payment after two RPC disconnects

Use the same [guide setup](#check-delayed-and-rejected-requests) and [MockERC20 binding](#run-with-mock-usdc) as the timeout test. This mode requires the guide to export `PaymentInterrupted`.

```sh
python tests/nova/run.py ../nova-artifacts --vela-version v0.4.0 \
  --usdc-rpc-recovery ../nova-guide/guide.md ../nova-guide/node_modules/typescript
```

The Manager keeps running. A loopback HTTP server inside the Node container forwards only the guide's completion lookups to Anvil. For each request ID it waits for the first matching `RequestCompleted` log, records its transaction hash and closes the socket before sending the response.

1. After the deposit disconnect, check the original receipt and stage. Read the chain directly to verify that Alice already has 1.234567 private USDC. Resume the same deposit and submit the transfer once.
2. After the transfer disconnect, check that Alice already has 0.580246 and Bob has 0.654321 private USDC. Resume the same transfer and match the recovered event to the transaction whose response was lost.
3. Claim unused fee funds and call `resume()` again. Verify both request IDs, one approval, one token pull, one invoice, unchanged balances and no additional transaction or fee.

The test uses the same custody, gas and fee checks as the timeout case. It exercises an interrupted read after a mined submission. The continuation stays in memory throughout the test.

## Resume transfer preparation after a confirmed USDC deposit

Use the [TypeScript setup above](#check-delayed-and-rejected-requests) with a guide exporting `TransferPreparationInterrupted` and the [verified MockERC20 binding](#run-with-mock-usdc).

```sh
python tests/nova/run.py ../nova-artifacts --vela-version v0.4.0 \
  --usdc-preparation-recovery ../nova-guide/guide.md ../nova-guide/node_modules/typescript
```

After the deposit completes, the SDK needs the TEE public key to encrypt the transfer. A loopback server forwards only the key lookup to Anvil and closes the socket before returning the first successful response. At this point the guide must still have the confirmed deposit receipt. Alice has 1.234567 private USDC, Bob has zero and no transfer has been submitted.

Two concurrent calls to `resume()` must share one successful key read and one transfer. Both must report the same completion. The test checks the final 0.580246 and 0.654321 USDC balances, a single approval and token pull, one invoice, custody, fees and gas. A further call after claiming the refund must leave balances and transaction counts unchanged.

This retry is safe because the failure happens before transfer submission. The continuation stays in the same process. If a send fails with an unknown outcome, reconcile it separately before trying another payment.

## Recover USDC receipts by transaction hash

Use the [guide and TypeScript setup](#check-delayed-and-rejected-requests) and the [mock USDC binding](#run-with-mock-usdc). The guide must export `ReceiptInterrupted` and use `submitRequest` to keep the transaction response.

```sh
python tests/nova/run.py ../nova-artifacts --vela-version v0.4.0 \
  --usdc-hash-recovery ../nova-guide/guide.md ../nova-guide/node_modules/typescript
```

The Manager stays online. A loopback server in the Node container drops the first successful `eth_getTransactionReceipt` response for each of three transactions in one payment. An independent Anvil connection records each mined block. At every interruption the guide must retain the original transaction hash and stage. The guide has no receipt or request ID yet.

1. **Approval.** Check the allowance of 1.234567 USDC and verify that the tokens have not moved. Resume the same approval before depositing.
2. **Deposit.** Let the app finish processing while the guide is interrupted. Check Alice's credit and the single token pull. Resume the original receipt by hash and match the request ID and submission block before transferring.
3. **Transfer.** Verify the settled private balances of 0.580246 and 0.654321 USDC. Recover the transfer receipt, claim the unused fees and resume once more. The sender's nonce, gas cost, custody, invoice count and balances must stay unchanged on the last resume.

The test checks recovery while the original transaction response is still in memory. It does not cover a page reload or a send that fails before returning a hash. Use [the completion lookup test](#resume-one-usdc-payment-after-two-rpc-disconnects) for a disconnect after the guide has received a request ID.

## Recover a USDC payment after restarting the client

Use the [TypeScript guide and packages above](#check-delayed-and-rejected-requests) and the [verified MockERC20 binding](#run-with-mock-usdc). The client uses a disposable unlocked Anvil account. No private key is written to the journal or passed on the command line.

```sh
python tests/nova/run.py ../nova-artifacts --vela-version v0.4.0 \
  --usdc-restart-recovery ../nova-guide/guide.md ../nova-guide/node_modules/typescript
```

The observer keeps Anvil and the Vela services running. The payment client exits immediately after recording each broadcast hash, before it waits for the receipt. Every launch runs in a new Node process with a new provider and signer. The observer supplies the same public payment intent, including the original sender nonce. The payment journal on the container's private temporary filesystem contains only transaction hashes. The client also saves a separate fingerprint of the initial parameters. It checks this fingerprint before continuing because a deposit receipt alone cannot identify the intended recipient.

| Saved hashes | What the next process does |
| --- | --- |
| Approval | Verify the original spender and amount, recheck the allowance and deposit once. |
| Approval and deposit | Recover the request ID from the processor's receipt, confirm the credit and send one private transfer. |
| All three | Recover both request IDs, confirm the payment and verify the decrypted sender events. |
| All three after the fee refund | Return the same IDs without another transaction. |

The observer verifies the original transactions independently. Alice starts with 1.234567 private USDC after the deposit and sends 0.654321 to Bob. The final balances must be 0.580246 and 0.654321 USDC. The test checks the invoice, custody, allowance, nonce, fees, refund and gas. Negative cases use a separate journal to check for stale or duplicate hashes, a missing receipt, a mismatched token, nonce or app, and a changed recipient, amount or invoice. These cases must all stop without another transaction.

The test also stops a separate client after it saves the intent but before it obtains an approval hash. On restart, even an unchanged sender nonce leaves the approval outcome uncertain. The client stops for reconciliation and preserves the fingerprint. Missing or truncated journals and a changed recipient must also stop the client without another transaction.

Recovery across processes is implemented by this test harness using the guide's payment helpers. The in-memory `resume()` callback is never serialized. The test assumes a trusted local filesystem, one sender and one writer. An unknown transaction or a stale journal must stop recovery before another send. The scenario covers client restarts while the chain and journal remain available.

## Recover USDC before the client receives a transaction hash

This variant uses the [same setup as the restart test](#recover-a-usdc-payment-after-restarting-the-client).
It runs only on the disposable local Anvil chain with one unlocked sender, one writer and a trusted temporary directory.

```sh
python tests/nova/run.py ../nova-artifacts --vela-version v0.4.0 \
  --usdc-broadcast-recovery ../nova-guide/guide.md ../nova-guide/node_modules/typescript
```

For each approval, deposit and transfer, a loopback HTTP server checkpoints the first possible block, the sender nonce and a fingerprint of the target, ETH value and exact call data. It forwards one `eth_sendTransaction` to Anvil and drops the socket after the node accepts it. The client exits without receiving a hash. The observer checks that the journal still contains only earlier transactions.

A fresh process searches up to 64 mined blocks by sender and nonce. It checks the call fingerprint, receipt and expected operation before appending a hash to the journal. The test stops the client again between saving that hash and removing the checkpoint. On the next launch it verifies the already recorded hash against the mined transaction and clears the checkpoint without appending a duplicate. A separate launch continues the payment. An unresolved checkpoint blocks another send. A missing or inconsistent checkpoint, an unused nonce, an invalid block range, a changed invoice or a different call must also stop recovery.

The observer checks one token approval, one pull, one deposit, one private transfer and one fee claim. It verifies both request IDs, the decrypted events, balances, custody, gas, fees and the refund across another restart. This test exercises lost RPC replies on a live local chain. It assumes no reorganization, competing writer or loss of the local files.

## Verify balance and transaction reports

```sh
python tests/nova/run.py ../nova-artifacts --vela-version v0.4.0 --reports
```

This ETH scenario uses the three pinned Nova release files. It registers a third wallet and grants it reporting permission for this application on the local Anvil chain. Report files stay in the test container's temporary filesystem.

1. Alice deposits 1 ETH and sends Bob 0.6 ETH with a 100-byte invoice. Bob withdraws 0.4 ETH to his own address. Leave the withdrawal pending to check that reporting preserves it.
2. Compare the wallet balances (0.4 ETH for Alice and 0.2 ETH for Bob) with on-chain custody and the auditor's downloaded balance report. Check the withdrawal and fee refund separately.
3. Download each user's history. Alice sees the deposit and transfer. Bob sees the same transfer and his withdrawal. Compare the type, nonce, accounts, ETH token, amount in wei, timestamp and invoice.
4. Use the actual timestamps in seconds to test inclusive boundaries, an exact second and empty windows before and after the activity. When payments share a second, keep every matching record in nonce order. Balances must stay current even when the transaction list is empty.
5. Download the balance report again and recheck both wallets, custody and Bob's pending payment.

For each of the nine reports, match the wallet's report ID to exactly one new submission, one successful completion and zero new user events in the subgraph. Repeat the counts after downloading and check that previous requests keep their original counts. Download and decrypt the report with the auditor's wallet, then check the application ID, request ID and authority address. The test covers both the raw hex ID and the ID prefixed by the application number.

For the first balance report and Alice's unfiltered history, fetch the same report again with `--decrypt=false`. Check the encrypted envelope and run `decryptreport --path` with the auditor's wallet. The decoded JSON must match the default download, including the invoice ID in Alice's history. The encrypted file must remain byte-for-byte unchanged, with no new request submitted.

## Run with mock USDC

Save [MockERC20.go from Vela v0.3.0](https://raw.githubusercontent.com/HorizenOfficial/vela/9263a0424d44fbdf4cb2a77ddfbc353796563f3c/pkg/blockchain/contracts/mockerc20/MockERC20.go) alongside the three Nova artifacts. The runner verifies the SHA-256 digest after normalizing CRLF and reads the deployment bytecode from the binding. No Go or Solidity installation is required.

```sh
python tests/nova/run.py ../nova-artifacts --erc20
```

This mode deploys [MockERC20](https://github.com/HorizenOfficial/vela/blob/9263a0424d44fbdf4cb2a77ddfbc353796563f3c/contracts/contracts/mocks/MockERC20.sol) with the symbol USDC and six decimals on the disposable chain. It tests ERC-20 payments only. It does not use a Circle deployment or real funds.

The local admin adds the token to the processor's allowlist and mints 10 USDC to Alice. Both wallets use the deployed address and six decimals. Alice deploys the payment app with `--allowed-tokens USDC`.

The test rejects a deposit with seven decimal places, then tries to deposit 1.234567 USDC with an allowance of only 1.234566. Neither attempt should create a request or move tokens. Alice then approves the exact deposit. All amounts below are in USDC.

| Step | Alice public | Alice private | Bob private | Bob pending | Bob public | App custody |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Mint and rejected deposits | 10 | 0 | 0 | 0 | 0 | 0 |
| Deposit 1.234567 | 8.765433 | 1.234567 | 0 | 0 | 0 | 1.234567 |
| Transfer 0.654321 | 8.765433 | 0.580246 | 0.654321 | 0 | 0 | 1.234567 |
| Withdraw 0.400001 | 8.765433 | 0.580246 | 0.254320 | 0.400001 | 0 | 0.834566 |
| Bob claims and retries | 8.765433 | 0.580246 | 0.254320 | 0 | 0.400001 | 0.834566 |
| Alice withdraws 0.123456 to Bob | 8.765433 | 0.456790 | 0.254320 | 0.123456 | 0.400001 | 0.711110 |
| Bob claims and retries | 8.765433 | 0.456790 | 0.254320 | 0 | 0.523457 | 0.711110 |

The test compares both wallets' balances with on-chain balances, allowance, custody and pending claims in integer token units. During withdrawal the processor still holds the pending tokens. The claim receipt must show exactly one USDC transfer from the processor to Bob. Only gas is deducted from Bob's ETH and his pending ETH refunds remain available. A repeat USDC claim must send no transaction.

The second withdrawal debits Alice's private balance and names Bob as the recipient. Alice's attempt to claim USDC must report nothing to claim and send no transaction. Only Alice receives the unused part of the 100 wei request fee. Bob claims exactly 0.123456 USDC, and his retry must send no transaction. Neither wallet's pending ETH changes during the claim.

## Run with ETH and mock USDC in one app

Use the same four files as the mock USDC test. Run this mode on its own.

```sh
python tests/nova/run.py ../nova-artifacts --mixed
```

Alice and Bob keep the same wallets and application ID throughout. After the mock USDC deposit and transfer above, Alice deposits 1 ETH and sends Bob 0.6 ETH privately. The test verifies that both ETH operations leave the USDC balances intact.

Bob withdraws both assets before claiming either. He repeats the sequence with different amounts and reverses the order of the claims. The table shows principal only. For each withdrawal the test adds exactly `100 wei - RequestCompleted.applicationFees` to Bob's pending ETH, including when he withdraws USDC.

| Round | ETH withdrawn | USDC withdrawn | Claim order | Bob's remaining private ETH | Bob's remaining private USDC |
| --- | ---: | ---: | --- | ---: | ---: |
| 1 | 0.4 | 0.400001 | USDC, then ETH | 0.2 | 0.254320 |
| 2 | 0.15 | 0.200003 | ETH, then USDC | 0.05 | 0.054317 |

After each withdrawal and claim, the test checks both wallets' public, private and pending balances and the processor's custody for each asset. The first claim must leave the other payout intact. Every paid claim is immediately retried and the retry must send no transaction. Bob's pending balances must both be zero at the end of each round. Alice retains 0.4 private ETH and 0.580246 private USDC.

## Run with ETH and mock USDC across two apps

Use the same four files as the mock USDC test.

```sh
python tests/nova/run.py ../nova-artifacts --multi-app
```

Alice deploys the same payment app twice on one processor. Alice and Bob register the same keys with both application IDs. Both apps use a single six-decimal mock USDC contract. The test alternates between the apps and uses distinct amounts to make a mix-up visible. It counts indexed rows by request ID on both apps after each step. A transfer adds two user events, a successful deposit or withdrawal adds one, and a rejected deposit adds none. Claims and the idle app must leave all counts unchanged.

| App | Asset | Alice deposits | Alice sends Bob | Bob withdraws | Final app custody |
| --- | --- | ---: | ---: | ---: | ---: |
| A | ETH | 1 | 0.6 | 0.4 | 0.6 |
| B | USDC | 2.345678 | 1.234567 | 0.700002 | 1.645676 |
| B | ETH | 0.7 | 0.3 | 0.12 | 0.58 |
| A | USDC | 1.234567 | 0.654321 | 0.400001 | 0.834566 |

After each operation the test checks both wallets' private balances in both apps. Only the selected app should receive the new payment request. Each app's custody must equal its two private balances for that asset, and their sum must match total custody.

Bob completes all four withdrawals before claiming. Pending claims are shared across applications for a given recipient and asset. With app A selected, Bob claims 1.100003 USDC. The full 0.52 ETH plus fee refunds must still be pending. With app B selected, he claims that ETH. The test verifies both receipts, gas costs, empty retries and the final balances.

## Compare apps with different token permissions

Use the same four files as the mock USDC test.

```sh
python tests/nova/run.py ../nova-artifacts --allowlists
```

The processor allows mock USDC and both wallets know its address. Alice deploys A with ETH only and B with ETH and USDC. She first deposits 1 ETH in A and sends Bob 0.6 ETH privately.

1. Alice approves exactly 2.345678 USDC and deposits it into A. This request must reach the app and complete with `FAILED` and `DEPOSIT_FAILED`. A missing approval or a connection error fails the test.
2. Neither app's state root may change. The failed request must emit no user event. The processor must credit Alice with the entire deposit as pending USDC and the unused part of her 100 wei fee budget as pending ETH. The test matches the refund events to the request ID, recipient, assets and amounts.
3. Alice claims USDC, checks that her pending ETH is intact, then claims ETH including earlier refunds. She approves the same amount of USDC again and deposits it successfully into B.
4. The test completes the ETH flows in both apps and the USDC flow in B using the amounts above. Bob receives 0.700002 USDC and 0.52 ETH plus fee refunds before gas. Both apps retain their respective ETH balances. Only B holds USDC (1.645676).

The runner checks both apps' private balances and custody after each step. Each claim receipt is checked and every empty retry must leave the sender's transaction count unchanged.

## Check the failure path

```sh
python tests/nova/run.py ../nova-artifacts --stop-authority
```

This stops only the test project's authority service. Expect `authorityservice:8081 did not become ready`, cleanup and exit code 1.

If cleanup also fails, the runner reports the project name and cleanup error on stderr and preserves the original failure. A cleanup failure alone also exits with an error. To check cleanup, image selection and report time filters without Docker, run `python -m unittest discover -s tests/nova`.
