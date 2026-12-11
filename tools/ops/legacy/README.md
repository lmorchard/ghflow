# Legacy identity trial setup

These scripts set up and remove the scratch repository and project board for the
agent identity trials described in [Agent identity](../../../docs/research/agent-identity.md).
The trials are complete, so the scripts are kept as historical operations evidence
rather than maintained tooling.

`identity-trial-setup.sh` creates the scratch repository and board.
`identity-trial-teardown.sh` removes them.
Both target the machine account named by the trial record, so read that record before
you run either script.
