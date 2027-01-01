## Data Privacy and Terms of Service Compliance

### Understanding the Risk

This MCP server enables AI assistants to query Synapse biomedical datasets using your personal access token. However, the [Synapse Terms of Service](https://www.synapse.org/TrustCenter:TermsOfService) explicitly prohibit redistribution of Synapse data.

When you use this server with external, cloud-based AI models:
1. Your queries and Synapse's responses are sent to the AI provider
2. The AI provider may store, log, or process this data
3. This storage could be interpreted as unauthorized redistribution under Synapse ToS

### Compliant Usage Scenarios

✅ **Safe to use:**
- Enterprise AI deployments with contractual data protection guarantees
- Self-hosted or local AI models (e.g., Ollama, LM Studio)
- Environments where you control data retention and the data is not redistributed

⚠️ **Only with model training turned off:**
- Consumer cloud AI plans (Claude, ChatGPT, Gemini, etc.). Turn off model training in the AI tool's settings before you connect. This doesn't stop the provider from storing conversations.

❌ **Do not use:**
- A consumer AI plan with controlled-access data or metadata (see [Synapse data access types](https://docs.synapse.org/synapse-docs/data-access-types))
- Any service without explicit guarantees that your controlled access data will not be retained or redistributed

### Write access

The assistant may be able to create, change, share or delete things in Synapse on your behalf.

A sign-in granted only Synapse's `openid` and `view` scopes (every sign-in for the read-only `/chatgpt` address, whatever it asks for, and a `/mcp` sign-in that asks for just those two) can't change anything. Its sign-in page says instead: "With this sign-in, the assistant can only read things in Synapse. It can't make changes on your behalf."

### Sign-in notice

The remote (OAuth) server shows this notice on its sign-in page, above Allow / Deny. Allow works only after you tick "I've read the notice above, the Synapse governance policies and the Terms of Service, and will follow them." Deny works without ticking. Local installs that use a personal access token skip this page.

### Your Responsibility

By using this MCP server, you acknowledge that:
- You are responsible for compliance with Synapse Terms of Service
- You will ensure any AI service you connect meets Synapse's data handling requirements
- You will use appropriate enterprise or self-hosted solutions if required by your data governance obligations

For questions about acceptable use, please consult the [Synapse Terms of Service](https://www.synapse.org/TrustCenter:TermsOfService) or contact Synapse support.
