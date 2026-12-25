package app

import (
	"os"
	"testing"

	"github.com/HorizenOfficial/vela-common-go/wasm/types"
)

func TestDeployRequiresTrigger(t *testing.T) {
	for _, params := range []string{
		"", "null", "{}", "{",
		`{"triggerContract":null}`,
		`{"triggerContract":""}`,
		`{"triggerContract":"0x1234"}`,
		`{"triggerContract":"0x0000000000000000000000000000000000000000"}`,
	} {
		result := Deploy(1, params)
		if result.Error == "" || len(result.State) != 0 {
			t.Errorf("Deploy(1, %q) must fail without creating state", params)
		}
	}
}

func TestGuideExecute(t *testing.T) {
	// A valid mixed-case address should survive deployment and receive the withdrawal.
	deployed := Deploy(1, `{"triggerContract":"0xaB00000000000000000000000000000000000000"}`)
	if deployed.Error != "" {
		t.Fatal(deployed.Error)
	}
	sender, eth := types.Address{1}, types.Address{}
	funded := DepositFunds(&sender, &eth, types.NewUint256(1_000_000_000_000_000_000), string(deployed.State))
	if funded.Error != "" {
		t.Fatal(funded.Error)
	}
	payload, err := os.ReadFile("testdata/execute.json")
	if err != nil {
		t.Fatal(err)
	}
	result := ProcessRequest(&sender, 1, string(payload), string(funded.State))
	if result.Error != "" {
		t.Fatal(result.Error)
	}
	if len(result.Withdrawals) != 1 || result.Withdrawals[0].DestinationAddress != (types.Address{0xab}) {
		t.Fatal("expected one withdrawal to the configured trigger")
	}
}
