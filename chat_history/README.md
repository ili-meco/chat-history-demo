# Chat History

This package is the source of truth for the durable governance-intake chat experience.

## Key files

- `persistence.py`: conversation, message, and feedback models; repository contract; in-memory implementation.
- `repositories.py`: ADLS Gen2/OneLake, Cosmos multi-item, and Cosmos single-document implementations.
- `web.py`: HTTP API, user partitioning, transcript reconstruction, Foundry calls, and backend selection.
- `templates/history_demo.html`: browser history, reopen, chat, feedback, and delete experience.

## Identity and conversation routing

- `conversation_id` is a UUID4 generated when `ConversationRecord` is created. The browser places it in API URLs when opening a conversation, sending a message, adding feedback, or deleting history.
- `message_id` is a separate UUID4 for one user or assistant turn. Every message also stores its parent `conversation_id`.
- `feedback_id` is stored as `feedback-<message_id>` by the repositories so one assistant message has one stable feedback record.
- `user_id` comes from the App Service Easy Auth principal header in an authenticated deployment. Repositories combine it with `conversation_id`; knowing another conversation UUID does not grant access.
- `state.active` in the HTML is the conversation selected in that page. It is not a persistent browser-tab ID. Two browser tabs may select different conversations, and each request carries its selected conversation UUID.
- Before invoking Foundry, `web.py` reloads all messages for only the selected conversation and formats them as the model transcript. Separate conversations do not share context.

### Storage mapping

- ADLS/OneLake: `<root>/<sha256-user-id>/conversations/<conversation-id>/...`
- Cosmos multi-item: `user_id` is the partition key; conversation, message, and feedback UUIDs are item IDs connected by `conversationId`.
- Cosmos single-document: `user_id` is the partition key and `conversation_id` is the item ID; messages and feedback are embedded in that item.

## Supporting files

These remain outside this package because they are shared with non-history application paths:

- `../auth.py`: Azure runtime identity and optional cross-tenant Fabric credential.
- `../workflow.py`: intake prompt and assessment execution; receives the reconstructed transcript.
- `../../../tests/test_persistence.py`: repository behavior and Cosmos single-document tests.
- `../../../tests/test_web.py`: create, message, feedback, list, and reopen API test.
- `../../../tests/test_auth.py`: cross-tenant Fabric credential tests.
- `../../../infra/history-demos/`: ADLS, Cosmos, Fabric, App Service, identity, and RBAC Bicep.

The old `governance_intake.persistence`, `governance_intake.azure_repositories`, and
`governance_intake.web` module paths are compatibility facades, so existing scripts and
deployments continue to work.
