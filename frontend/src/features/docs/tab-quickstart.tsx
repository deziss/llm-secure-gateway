import { Link } from "@tanstack/react-router";
import { ArrowRight, Code2, KeyRound, Radio, Terminal } from "lucide-react";
import { buttonVariants } from "@/components/ui/button";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { cn } from "@/lib/cn";
import { Callout, CodeBlock } from "./components";

export function QuickstartTab() {
  const baseUrl = typeof window !== "undefined" ? window.location.origin : "https://your-gateway";

  const curlSnippet = `curl ${baseUrl}/v1/chat/completions \\
  -H "Authorization: Bearer sk-gateway-YOUR_KEY" \\
  -H "Content-Type: application/json" \\
  -d '{
    "model": "auto",
    "messages": [
      { "role": "user", "content": "Summarize how prefix-aware routing works." }
    ],
    "max_tokens": 256
  }'`;

  const pythonSnippet = `from openai import OpenAI

client = OpenAI(
    base_url="${baseUrl}/v1",
    api_key="sk-gateway-YOUR_KEY",
)

resp = client.chat.completions.create(
    model="auto",
    messages=[{"role": "user", "content": "Hello from the gateway!"}],
    max_tokens=256,
)
print(resp.choices[0].message.content)`;

  const streamSnippet = `from openai import OpenAI

client = OpenAI(
    base_url="${baseUrl}/v1",
    api_key="sk-gateway-YOUR_KEY",
)

stream = client.chat.completions.create(
    model="auto",
    messages=[{"role": "user", "content": "Write a concise deployment checklist."}],
    stream=True,
)
for chunk in stream:
    delta = chunk.choices[0].delta.content
    if delta:
        print(delta, end="", flush=True)`;

  const codingAgentSnippet = `{
  "openai.baseUrl": "${baseUrl}/v1",
  "openai.apiKey": "sk-gateway-YOUR_KEY",
  "model": "auto"
}`;

  const envSnippet = `export OPENAI_BASE_URL="${baseUrl}/v1"
export OPENAI_API_KEY="sk-gateway-YOUR_KEY"`;

  return (
    <div className="space-y-4">
      <Panel>
        <PanelHeader
          icon={<KeyRound aria-hidden />}
          title="1. Create a project API key"
          description="Every inference request authenticates with a Bearer key scoped to a project's model permissions and rate limits."
        />
        <div className="flex flex-col gap-3 p-4 sm:flex-row sm:items-center sm:justify-between">
          <div className="space-y-1 text-sm text-ink-muted">
            <p>
              Open <strong className="text-ink">Projects</strong>, select or create a project, and
              mint an API key (
              <code className="font-mono text-caption text-ink">sk-gateway-...</code>
              ). Copy it once—only its hash is stored.
            </p>
            <p className="text-caption">
              Your gateway base URL is{" "}
              <code className="rounded-control bg-inset px-1.5 py-0.5 font-mono text-ink">
                {baseUrl}/v1
              </code>
              .
            </p>
          </div>
          <Link
            to="/projects"
            className={cn(buttonVariants({ variant: "primary", size: "sm" }), "shrink-0")}
          >
            Go to Projects
            <ArrowRight aria-hidden />
          </Link>
        </div>
      </Panel>

      <Panel>
        <PanelHeader
          icon={<Terminal aria-hidden />}
          title="2. Send your first request (cURL)"
          description="Calls the OpenAI-compatible chat completions endpoint with Bearer auth."
        />
        <div className="space-y-3 p-4">
          <CodeBlock title="Chat completion" language="bash" code={curlSnippet} />
          <Callout tone="info" title="Replace the placeholder key and model">
            Use <code className="font-mono text-ink">"auto"</code> to let the router pick an allowed
            backend, or pass an exact model name from{" "}
            <code className="font-mono text-ink">GET /v1/models</code> or a configured alias.
          </Callout>
        </div>
      </Panel>

      <Panel>
        <PanelHeader
          icon={<Code2 aria-hidden />}
          title="3. Python OpenAI SDK"
          description="Drop-in compatible with the official openai package—just override base_url."
        />
        <div className="p-4">
          <CodeBlock title="client.py" language="python" code={pythonSnippet} />
        </div>
      </Panel>

      <Panel>
        <PanelHeader
          icon={<Radio aria-hidden />}
          title="4. Streaming responses (SSE)"
          description="Set stream=True to receive Server-Sent Events token by token."
        />
        <div className="p-4">
          <CodeBlock title="stream.py" language="python" code={streamSnippet} />
        </div>
      </Panel>

      <Panel>
        <PanelHeader
          icon={<Code2 aria-hidden />}
          title="5. VS Code, Copilot & coding agents"
          description="Point any OpenAI-compatible IDE plugin or CLI agent at your gateway URL."
        />
        <div className="space-y-3 p-4">
          <CodeBlock title="Shell environment" language="bash" code={envSnippet} />
          <CodeBlock
            title="IDE / agent settings example"
            language="json"
            code={codingAgentSnippet}
          />
          <Callout tone="info" title="Session isolation for multi-agent tools">
            If your coding agent spawns subagents, pass{" "}
            <code className="font-mono text-ink">x-llm-gateway-session-id</code> and{" "}
            <code className="font-mono text-ink">x-llm-gateway-agent</code> headers. See the{" "}
            <strong className="text-ink">Guidelines</strong> tab for the full header table.
          </Callout>
        </div>
      </Panel>
    </div>
  );
}
