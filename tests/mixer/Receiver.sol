// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

// Empty calldata accepts 60 wei and returns 40 to MixerTrigger. Nonempty
// calldata rejects the entire payment, exercising the trigger's revert path.
contract Receiver {
    receive() external payable {
        require(msg.value == 100, "expected 100 wei");
        (bool ok, ) = payable(msg.sender).call{value: 40}("");
        require(ok, "refund failed");
    }

    fallback() external payable {
        revert("payment rejected");
    }
}
