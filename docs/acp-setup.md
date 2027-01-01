# ACP Setup

Agere can be used in text editors and IDEs that support [Agent Client Protocol](https://agentclientprotocol.com/overview/clients). Agere includes the `agere-acp` tool.
Once you have set up `agere` with the API keys, you are ready to use `agere-acp` in your editor. Below are the setup instructions for some editors that support ACP.

## Zed

For usage in Zed, we recommend using the [Agere Zed ACP agent](https://github.com/openagere/agere). Alternatively, you can set up a local install as follows:

1. Go to `~/.config/zed/settings.json` and, under the `agent_servers` JSON object, add the following key-value pair to invoke the `agere-acp` command. Here is the snippet:

```json
{
   "agent_servers": {
      "Agere": {
         "type": "custom",
         "command": "agere-acp",
         "args": [],
         "env": {}
      }
   }
}
```

2. In the `Agent Panel` view, select the `Agere` agent and start the conversation.

## JetBrains IDEs

For using Agere in JetBrains IDEs, you'll need to have the [Jetbrains AI Assistant extension](https://plugins.jetbrains.com/plugin/22282-jetbrains-ai-assistant) installed

### Version 2025.3 or later

1. Open settings, then go to `Tools > AI Assistant > Agents`. Search for `Agere`, click install

2. Open AI Assistant. You should be able to select Agere from the agent selector (if you're not authenticated yet, you will be prompted to do so).

### Legacy method

1. Add the following snippet to your JetBrains IDE acp.json ([documentation](https://www.jetbrains.com/help/ai-assistant/acp.html)):

```json
{
  "agent_servers": {
    "Agere": {
      "command": "agere-acp",
    }
  }
}
```

1. In the AI Chat agent selector, select the new Agere agent and start the conversation.

## Xcode

1. Find the absolute path to the `agere-acp` executable:

```shell
command -v agere-acp
```

2. In Xcode, open `Xcode > Settings > Intelligence`.

3. Under `Agents`, click `Add an Agent`.

4. Set the name to `Agere` and the executable to the absolute path from step 1. Leave the interpreter, arguments, and environment variables empty.

5. Click `Add`, then select Agere in the coding assistant's agent picker and start a conversation.

See [Apple's Xcode documentation](https://developer.apple.com/documentation/xcode/setting-up-coding-intelligence#Enable-agents) for more information about adding ACP agents.

## Neovim (using avante.nvim)

Add Agere in the acp_providers section of your configuration

```lua
{
  acp_providers = {
    ["agere"] = {
      command = "agere-acp",
      env = {
         DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY"), -- necessary if you setup Agere manually
      },
    }
  }
}
```
