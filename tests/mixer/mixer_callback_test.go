// run.py places this file alongside Vela's trigger_system_test.go in a
// temporary checkout so it can use the same deployment and account helpers.
package system

import (
	"encoding/hex"
	"encoding/json"
	"fmt"
	"math/big"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	vc "github.com/HorizenOfficial/vela-common-go/common"
	"github.com/HorizenOfficial/vela-nova/wallet/app"
	"github.com/HorizenOfficial/vela-nova/wallet/cmd"
	"github.com/HorizenOfficial/vela/pkg/blockchain"
	"github.com/HorizenOfficial/vela/pkg/blockchain/contracts/processorendpoint"
	"github.com/HorizenOfficial/vela/pkg/common"
	ct "github.com/HorizenOfficial/vela/pkg/common/testutil"
	"github.com/HorizenOfficial/vela/pkg/testutil"
	"github.com/HorizenOfficial/vela/pkg/testutil/fullstack"
	"github.com/ethereum/go-ethereum/accounts/abi/bind/v2"
	eth "github.com/ethereum/go-ethereum/common"
	"github.com/ethereum/go-ethereum/common/hexutil"
	"github.com/stretchr/testify/require"
)

const mixerTimeout = 75 * time.Second

func deployMixerContract(t *testing.T, s *fullstack.FullStackSystemTestSuite, file string, args []byte) eth.Address {
	t.Helper()
	h := s.GetSimTestHelper()
	raw, err := os.ReadFile(filepath.Join(os.Getenv("MIXER_FIXTURES"), "bin", file+".bin"))
	require.NoError(t, err)
	code, err := hex.DecodeString(strings.TrimSpace(string(raw)))
	require.NoError(t, err)
	require.NotEmpty(t, code)
	address, tx, err := bind.DeployContract(h.Deployer, code, h.Client(), args)
	require.NoError(t, err)
	mined, err := bind.WaitDeployed(t.Context(), h.Client(), tx.Hash())
	require.NoError(t, err)
	require.Equal(t, address, mined)
	return address
}

func deployMixerWithNova(t *testing.T, s *fullstack.FullStackSystemTestSuite, trigger eth.Address) common.ApplicationIdType {
	t.Helper()
	sender, key, err := s.CreateFundedAccount()
	require.NoError(t, err)
	s.GrantDeployerRole(sender)
	h := s.GetSimTestHelper()
	chainID, err := h.Client().ChainID(t.Context())
	require.NoError(t, err)
	client := blockchain.SetupNewBlockChainClientConnected(
		h.Client(), h.ProcessorContractAddress, h.TeeSignerAddress, bind.NewKeyedTransactor(key.PrivateKey, chainID),
	)
	cfg := &app.Config{
		KeySecp: key, ProcessorEndpointAddress: &h.ProcessorContractAddress,
		AuthorityServiceURL:       s.GetAuthorityServiceURL(),
		BlockchainPollingInterval: 1, BlockchainPollingTimeout: 60,
	}
	file := filepath.Join(t.TempDir(), app.ConfFileName)
	require.NoError(t, app.SaveConfigToFile(&app.Config{}, file))
	deploy := cmd.NewDeployAppCommand(cfg, client, file)
	deploy.SubgraphClient = s.GetSubgraphClient()
	params, err := json.Marshal(map[string]string{"triggerContract": trigger.Hex()})
	require.NoError(t, err)
	// Nova's Cobra Run prints Exec errors and can save the assigned ID on
	// timeout. Parse the real flags and require confirmation from Exec.
	require.NoError(t, deploy.Command().ParseFlags([]string{
		"--wasm", filepath.Join(os.Getenv("MIXER_FIXTURES"), "guest", "mixer.wasm"),
		"--trigger", trigger.Hex(), "--deploy-payload", string(params),
	}))
	require.NoError(t, deploy.Exec(t.Context()))

	saved, err := app.LoadConfigFromFile(file)
	require.NoError(t, err)
	id := saved.ApplicationID
	require.NotZero(t, id)
	_, err = s.WaitForAppStateInBlockchain(id, mixerTimeout)
	require.NoError(t, err)
	require.Equal(t, trigger, s.GetTriggerContract(id))
	require.Equal(t, uint64(id), s.GetTriggerAppId(trigger))
	return id
}

// WaitForTrustProcessRequest returns the first completed callback, even on a
// later payment. Read the trigger's RequestSubmitted event for this step only.
func mixerCallback(t *testing.T, s *fullstack.FullStackSystemTestSuite, id common.ApplicationIdType, trigger eth.Address, start uint64) *common.UpdatePayload {
	t.Helper()
	h := s.GetSimTestHelper()
	endpoint := processorendpoint.NewProcessorEndpoint()
	events, err := bind.FilterEvents(
		endpoint.Instance(h.Client(), h.ProcessorContractAddress),
		&bind.FilterOpts{Start: start, Context: t.Context()},
		endpoint.UnpackRequestSubmittedEvent, []any{uint64(id)}, nil, []any{trigger},
	)
	require.NoError(t, err)
	defer events.Close()
	var ids []common.RequestIdType
	for events.Next() {
		ids = append(ids, events.Value().RequestId)
	}
	require.NoError(t, events.Error())
	require.Len(t, ids, 1)
	rid := ids[0]
	require.NotZero(t, rid)
	require.NoError(t, s.AssertRequestCompleted(rid, mixerTimeout))
	reply, err := s.GetRequestUpdatePayload(rid)
	require.NoError(t, err)
	require.Equal(t, rid, reply.RequestID)
	require.Equal(t, id, reply.ApplicationID)
	require.Zero(t, reply.ErrorCode)
	return reply
}

func TestStarterKitMixerCallback(t *testing.T) {
	type payment struct {
		value, received, refund int64
		calldata, outcome       string
		useReceiver             bool
	}
	pay := func(value int64) payment { return payment{value, value, 0, "0x", "success", false} }
	partial := payment{100, 60, 40, "0x", "success", true}
	revert := payment{100, 0, 100, "0x01", "failure", true}
	for _, tc := range []struct {
		name    string
		deposit int64
		steps   []payment
	}{
		{"payment", 10_000, []payment{pay(100)}},
		{"partial_refund", 10_000, []payment{partial}},
		{"target_revert", 10_000, []payment{revert}},
		// Reuse the same 100 wei on one app. The next payment needs the
		// entire preceding refund, including the last 40 wei.
		{"recovery", 100, []payment{revert, partial, pay(40)}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			s := fullstack.NewWasmRuntimeSuite(t)
			defer s.Cleanup()
			require.NoError(t, s.StartExecutor())
			require.NoError(t, s.StartManager())
			h := s.GetSimTestHelper()
			trigger := deployMixerContract(t, s, "MixerTrigger_sol_MixerTrigger", eth.LeftPadBytes(h.ProcessorContractAddress.Bytes(), 32))
			eoa := eth.HexToAddress("0x00000000000000000000000000000000000000f1")
			var receiver eth.Address
			if tc.steps[0].useReceiver {
				receiver = deployMixerContract(t, s, "Receiver_sol_Receiver", nil)
			}
			id := deployMixerWithNova(t, s, trigger)
			keys := testutil.NewCryptoHelper()
			user := createTriggerAccount(t, s, keys)
			associateTriggerKey(t, s, keys, user, id, mixerTimeout)
			pub, err := s.GetExecutorCommunicationKey()
			require.NoError(t, err)
			readUserEvent := func(update *common.UpdatePayload, dest any) {
				t.Helper()
				ev := findUserEvent(update.Events, user)
				require.NotNil(t, ev)
				plain, err := keys.DecryptEvent(user, ev, pub)
				require.NoError(t, err)
				require.NoError(t, json.Unmarshal(plain, dest))
			}
			submit := func(req *common.Request) *common.UpdatePayload {
				t.Helper()
				require.NoError(t, s.SubmitRequest(req))
				require.NoError(t, s.AssertRequestCompleted(req.RequestID, mixerTimeout))
				update, err := s.GetRequestUpdatePayload(req.RequestID)
				require.NoError(t, err)
				require.Equal(t, req.RequestID, update.RequestID)
				require.Equal(t, id, update.ApplicationID)
				require.Zero(t, update.ErrorCode)
				return update
			}
			deposit, err := keys.CreateDepositRequest(id, ct.GenerateRandomRequestID(), user, big.NewInt(tc.deposit), pub)
			require.NoError(t, err)
			var initial struct{ Type, BalanceAfter string }
			funding := submit(deposit)
			readUserEvent(funding, &initial)
			require.Equal(t, "deposit", initial.Type)
			require.Equal(t, hexutil.EncodeBig(big.NewInt(tc.deposit)), initial.BalanceAfter)
			require.Equal(t, big.NewInt(tc.deposit), s.GetAppCustody(id, vc.ETH_TOKEN))
			require.Zero(t, s.GetEthBalance(trigger).Sign())

			root := funding.NewStateRoot
			available := tc.deposit
			for i, step := range tc.steps {
				target := eoa
				if step.useReceiver {
					target = receiver
				}
				before := s.GetEthBalance(target)
				start, err := h.Client().BlockNumber(t.Context())
				require.NoError(t, err)
				payload, err := json.Marshal(map[string]any{
					"command": "execute",
					"execute": map[string]string{
						"target": target.Hex(), "value": hexutil.EncodeBig(big.NewInt(step.value)), "data": step.calldata,
					},
				})
				require.NoError(t, err)
				req, err := keys.CreateProcessRequest(id, ct.GenerateRandomRequestID(), user, payload, pub)
				require.NoError(t, err)
				action := submit(req)
				require.Equal(t, root, action.PrevStateRoot)
				require.Len(t, action.Withdrawals, 1)
				require.Equal(t, trigger, action.Withdrawals[0].DestinationAddress)
				require.Equal(t, big.NewInt(step.value), action.Withdrawals[0].Amount.ToInt())
				require.Len(t, action.AppEvents, 1)
				// The first ABI word starts with the bytes16 lock ID.
				require.GreaterOrEqual(t, len(action.AppEvents[0].Data), 32)
				lockID := hex.EncodeToString(action.AppEvents[0].Data[:16])
				require.Equal(t, fmt.Sprintf("%032x", i+1), lockID)

				// A target revert must still produce a successful callback.
				reply := mixerCallback(t, s, id, trigger, start+1)
				require.Equal(t, action.NewStateRoot, reply.PrevStateRoot)
				require.NotEqual(t, reply.PrevStateRoot, reply.NewStateRoot)
				require.Equal(t, reply.NewStateRoot, s.GetStateRoot(id))
				root = reply.NewStateRoot
				require.Empty(t, reply.AppEvents)
				require.Empty(t, reply.Withdrawals)
				require.Equal(t, i+1, s.TrustProcessCount())
				require.Zero(t, s.GetTriggerQueueSize().Sign())

				var result struct{ Type, LockID, Outcome, Remain, Balance string }
				readUserEvent(reply, &result)
				require.Equal(t, "execution_outcome", result.Type)
				require.Equal(t, lockID, result.LockID)
				require.Equal(t, step.outcome, result.Outcome)
				refund, err := hexutil.DecodeBig(result.Remain)
				require.NoError(t, err)
				balance, err := hexutil.DecodeBig(result.Balance)
				require.NoError(t, err)
				received := new(big.Int).Sub(s.GetEthBalance(target), before)
				require.Equal(t, big.NewInt(step.refund).String(), refund.String(), "refund in wei")
				require.Equal(t, big.NewInt(step.received).String(), received.String(), "recipient delta in wei")
				require.Equal(t, big.NewInt(available-step.value+step.refund).String(), balance.String())
				require.Equal(t, balance.String(), s.GetAppCustody(id, vc.ETH_TOKEN).String(), "app custody in wei")
				require.Equal(t, big.NewInt(available), new(big.Int).Add(balance, received))
				available = balance.Int64()
				require.Zero(t, s.GetEthBalance(trigger).Sign())
				s.AssertNoStateUpdateErrors(t)
				t.Logf("Mixer: received=%s refund=%s private=%s wei", received, refund, balance)
			}
		})
	}
}
