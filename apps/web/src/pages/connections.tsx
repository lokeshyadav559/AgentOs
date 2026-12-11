import { useState } from "react";
import { api, type Connector } from "../api";
import { Card, useApi, Btn, Field, Input, Form, ErrorBox, Badge, Empty } from "../ui";

const HELP: Record<Connector["provider"], { title: string; url: string; token: string }> = {
  jira: {
    title: "Jira",
    url: "https://jira.example.com (or https://you.atlassian.net)",
    token: "Personal access token (Jira Server / Data Center), or API token for Jira Cloud",
  },
  gitlab: {
    title: "GitLab",
    url: "https://gitlab.example.com",
    token: "Personal access token with the api scope",
  },
};

export function ConnectionsPage({ projectId }: { projectId: string }) {
  const list = useApi(() => (projectId ? api.connectors(projectId) : Promise.resolve([])), [projectId]);
  if (!projectId) return <div className="page"><h1>Connections</h1><Empty>Select a project.</Empty></div>;
  return (
    <div className="page">
      <h1>Connections</h1>
      <p className="muted">Connect Jira or GitLab, then use <strong>Import issue</strong> on the Tasks page.</p>
      {(list.data ?? []).map((c) => (
        <ConnectorCard key={c.provider} projectId={projectId} connector={c} onSaved={() => list.reload()} />
      ))}
    </div>
  );
}

function ConnectorCard({ projectId, connector, onSaved }: { projectId: string; connector: Connector; onSaved: () => void }) {
  const help = HELP[connector.provider];
  const [url, setUrl] = useState(connector.url ?? "");
  const [email, setEmail] = useState(connector.email ?? "");
  const [token, setToken] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [ok, setOk] = useState<string | null>(null);
  return (
    <Card title={help.title} actions={connector.connected ? <Badge tone="ok">connected</Badge> : <Badge>not connected</Badge>}>
      <Form onSubmit={async () => {
        setError(null); setOk(null);
        try {
          const r = await api.saveConnector(projectId, connector.provider, { url, token, email: email || undefined });
          setToken("");
          setOk(`Connected as ${r.user ?? "unknown user"}.`);
          onSaved();
        } catch (e) {
          setError(e instanceof Error ? e.message : String(e));
        }
      }}>
        <Field label={`URL — ${help.url}`}><Input value={url} onChange={setUrl} /></Field>
        {connector.provider === "jira" && (
          <Field label="Email — Jira Cloud only; leave empty for a personal access token"><Input value={email} onChange={setEmail} /></Field>
        )}
        <Field label={help.token}><Input value={token} onChange={setToken} type="password" /></Field>
        <ErrorBox error={error} />
        {ok && <p className="small">{ok}</p>}
        <Btn kind="primary" type="submit">{connector.connected ? "Update" : "Connect"}</Btn>
      </Form>
    </Card>
  );
}
