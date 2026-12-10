# liz: the AI assistant in Rancher

The `liz` component installs Liz, the SUSE AI Assistant, on the Rancher
server: the `rancher-ai-agent` chart and the `rancher-ai-ui` extension,
answering through Amazon Bedrock. It needs the `rancher` component and a
Bedrock API key:

```yaml
secrets:
  bedrock_token: op://Work/Bedrock/api key

components:
  liz:
    model: us.amazon.nova-pro-v1:0     # the default
    # bedrock_region: us-east-1        # default: the environment's region
```

- The model and key are chart values, so a reinstall or `suse-demo up` keeps them.
  Set by hand under Global Settings -> AI Assistant, a later `helm upgrade`
  blanks them.
- **Agent 1.1.1 cannot hold a conversation with the Claude 5-5 models.** It
  replays thinking blocks after rewriting earlier messages, so the first
  answer works and the second fails with `Invalid signature in thinking
  block`. It looks like a dead connection, not an error. Nova Pro has no
  thinking blocks and works.
- The agent is installed with `helm`, not from Rancher's catalog. Every
  published chart declares `rancher-version < 2.14` and `kube-version <
  1.35`, so the catalog refuses it on this Rancher; the annotations are
  stale and the agent runs fine.
