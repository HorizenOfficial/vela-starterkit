// run.py places this file alongside Vela's trigger_system_test.go in a
// temporary checkout so it can use the same deployment and account helpers.
package system

import (
	"encoding/hex"
	"encoding/json"
	"math/big"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	vc "github.com/HorizenOfficial/vela-common-go/common"
	"github.com/HorizenOfficial/vela/pkg/common"
	ct "github.com/HorizenOfficial/vela/pkg/common/testutil"
	"github.com/HorizenOfficial/vela/pkg/testutil"
	"github.com/HorizenOfficial/vela/pkg/testutil/fullstack"
	"github.com/ethereum/go-ethereum/accounts/abi/bind/v2"
	eth "github.com/ethereum/go-ethereum/common"
	"github.com/ethereum/go-ethereum/common/hexutil"
	"github.com/stretchr/testify/require"
)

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

func TestStarterKitMixerCallback(t *testing.T) {
	const timeout = 75 * time.Second
	const depositWei, lockedWei = 10_000, 100
	wasm, err := os.ReadFile(filepath.Join(os.Getenv("MIXER_FIXTURES"), "guest", "mixer.wasm"))
	require.NoError(t, err)
	for _, tc := range []struct {
		name, calldata, outcome string
		received, refund        int64
	}{
		{"payment", "0x", "success", 100, 0},
		{"partial_refund", "0x", "success", 60, 40},
		{"target_revert", "0x01", "failure", 0, 100},
	} {
		t.Run(tc.name, func(t *testing.T) {
			s := fullstack.NewWasmRuntimeSuite(t)
			defer s.Cleanup()
			require.NoError(t, s.StartExecutor())
			require.NoError(t, s.StartManager())
			processor := s.GetSimTestHelper().ProcessorContractAddress
			trigger := deployMixerContract(t, s, "MixerTrigger_sol_MixerTrigger", eth.LeftPadBytes(processor.Bytes(), 32))
			target := eth.HexToAddress("0x00000000000000000000000000000000000000f1")
			if tc.name != "payment" {
				target = deployMixerContract(t, s, "Receiver_sol_Receiver", nil)
			}
			params, err := json.Marshal(map[string]string{"triggerContract": trigger.Hex()})
			require.NoError(t, err)
			id := deployTriggerApp(t, s, wasm, trigger, params, timeout)
			require.Equal(t, trigger, s.GetTriggerContract(id))
			require.Equal(t, uint64(id), s.GetTriggerAppId(trigger))

			keys := testutil.NewCryptoHelper()
			user := createTriggerAccount(t, s, keys)
			associateTriggerKey(t, s, keys, user, id, timeout)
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
				require.NoError(t, s.AssertRequestCompleted(req.RequestID, timeout))
				update, err := s.GetRequestUpdatePayload(req.RequestID)
				require.NoError(t, err)
				return update
			}
			deposit, err := keys.CreateDepositRequest(id, ct.GenerateRandomRequestID(), user, big.NewInt(depositWei), pub)
			require.NoError(t, err)
			var initial struct{ Type, BalanceAfter string }
			readUserEvent(submit(deposit), &initial)
			require.Equal(t, "deposit", initial.Type)
			require.Equal(t, hexutil.EncodeUint64(depositWei), initial.BalanceAfter)
			require.Equal(t, big.NewInt(depositWei), s.GetAppCustody(id, vc.ETH_TOKEN))
			before := s.GetEthBalance(target)
			require.Zero(t, s.GetEthBalance(trigger).Sign())

			payload, err := json.Marshal(map[string]any{
				"command": "execute",
				"execute": map[string]string{
					"target": target.Hex(), "value": hexutil.EncodeUint64(lockedWei), "data": tc.calldata,
				},
			})
			require.NoError(t, err)
			req, err := keys.CreateProcessRequest(id, ct.GenerateRandomRequestID(), user, payload, pub)
			require.NoError(t, err)
			action := submit(req)
			require.Len(t, action.Withdrawals, 1)
			require.Equal(t, trigger, action.Withdrawals[0].DestinationAddress)
			require.Equal(t, big.NewInt(lockedWei), action.Withdrawals[0].Amount.ToInt())
			require.Len(t, action.AppEvents, 1)
			// The first ABI word starts with the bytes16 lock ID.
			require.GreaterOrEqual(t, len(action.AppEvents[0].Data), 32)
			lockID := hex.EncodeToString(action.AppEvents[0].Data[:16])

			// A target revert must still produce a successful callback.
			rid, reply, err := s.WaitForTrustProcessRequest(timeout)
			require.NoError(t, err)
			require.NotZero(t, rid)
			require.Equal(t, rid, reply.RequestID)
			require.Equal(t, id, reply.ApplicationID)
			require.Zero(t, reply.ErrorCode)
			require.Equal(t, action.NewStateRoot, reply.PrevStateRoot)
			require.NotEqual(t, reply.PrevStateRoot, reply.NewStateRoot)
			require.Equal(t, reply.NewStateRoot, s.GetStateRoot(id))
			require.Empty(t, reply.AppEvents)
			require.Empty(t, reply.Withdrawals)
			require.Equal(t, 1, s.TrustProcessCount())
			require.Zero(t, s.GetTriggerQueueSize().Sign())

			var result struct{ Type, LockID, Outcome, Remain, Balance string }
			readUserEvent(reply, &result)
			require.Equal(t, "execution_outcome", result.Type)
			require.Equal(t, lockID, result.LockID)
			require.Equal(t, tc.outcome, result.Outcome)
			refund, err := hexutil.DecodeBig(result.Remain)
			require.NoError(t, err)
			balance, err := hexutil.DecodeBig(result.Balance)
			require.NoError(t, err)
			received := new(big.Int).Sub(s.GetEthBalance(target), before)
			require.Equal(t, big.NewInt(tc.refund).String(), refund.String(), "refund in wei")
			require.Equal(t, big.NewInt(tc.received).String(), received.String(), "recipient delta in wei")
			require.Equal(t, big.NewInt(depositWei-lockedWei+tc.refund), balance)
			require.Equal(t, balance, s.GetAppCustody(id, vc.ETH_TOKEN))
			require.Equal(t, big.NewInt(depositWei), new(big.Int).Add(balance, received))
			require.Zero(t, s.GetEthBalance(trigger).Sign())
			s.AssertNoStateUpdateErrors(t)
			t.Logf("Mixer: received=%s refund=%s private=%s wei", received, refund, balance)
		})
	}
}
