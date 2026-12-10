import { ArrowUpRight, AudioLines, CircleAlert, Music2 } from "lucide-react";
import { useState, type FormEvent } from "react";
import {
  api,
  asMessage,
  describeConnection,
  type Connection,
  type Provider,
} from "./api";
import { Button } from "./components/ui/button";
import { Card } from "./components/ui/card";

export function Notice({ message }: { message: string }) {
  return (
    <p className="notice" role="alert">
      <CircleAlert size={18} aria-hidden />
      {message}
    </p>
  );
}

function SpotifyLink({ connected }: { connected: boolean }) {
  const returnTo = import.meta.env.DEV
    ? "dashboard"
    : window.location.port === "4173" && import.meta.env.MODE !== "embedded"
      ? "preview"
      : "app";
  const address = new URL(
    `/api/auth/spotify?return_to=${returnTo}`,
    window.location.href,
  );
  if (address.hostname === "localhost") address.hostname = "127.0.0.1";
  return (
    <Button asChild size="sm" variant={connected ? "outline" : "default"}>
      <a href={address.href}>
        {connected ? "Подключить другой аккаунт" : "Подключить Spotify"}
        <ArrowUpRight aria-hidden />
      </a>
    </Button>
  );
}

function YandexForm({ onConnect }: { onConnect: () => void }) {
  const [token, setToken] = useState("");
  const [pending, setPending] = useState(false);
  const [failure, setFailure] = useState("");

  async function connect(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pending || !token.trim()) return;
    setPending(true);
    setFailure("");
    try {
      await api.connectYandex(token.trim());
      setToken("");
      onConnect();
    } catch (error) {
      setFailure(asMessage(error));
    } finally {
      setPending(false);
    }
  }

  return (
    <form className="token-form" onSubmit={connect}>
      <p>
        Получи OAuth-токен своего аккаунта и вставь значение{" "}
        <code>access_token</code>.
      </p>
      <a href="https://ym.marshal.dev/token/" target="_blank" rel="noreferrer">
        Как получить токен
        <ArrowUpRight size={14} aria-hidden />
      </a>
      <label htmlFor="yandex-token">OAuth-токен</label>
      <div className="inline-form">
        <input
          id="yandex-token"
          type="password"
          autoComplete="off"
          autoCapitalize="none"
          spellCheck={false}
          value={token}
          onChange={(event) => setToken(event.target.value)}
        />
        <Button type="submit" size="sm" disabled={pending || !token.trim()}>
          {pending ? "Подключаем…" : "Подключить"}
        </Button>
      </div>
      {failure && <Notice message={failure} />}
    </form>
  );
}

const platforms = {
  yandex: { name: "Яндекс Музыка", role: "Источник", icon: Music2 },
  spotify: { name: "Spotify", role: "Назначение", icon: AudioLines },
};

function AccountCard({
  accounts,
  provider,
  onConnect,
  onDisconnect,
  loading,
}: {
  accounts: Connection[];
  provider: Provider;
  onConnect: () => void;
  onDisconnect: (account: Connection) => void;
  loading: boolean;
}) {
  const [showToken, setShowToken] = useState(false);
  const platform = platforms[provider];
  const connected = accounts.length > 0;
  const Icon = platform.icon;
  return (
    <Card className="account-card">
      <div className="account-heading">
        <span className={`platform-icon ${provider}`}>
          <Icon size={22} aria-hidden />
        </span>
        <div>
          <p className="muted small">{platform.role}</p>
          <h3>{platform.name}</h3>
        </div>
        <span className={`connection-status ${connected ? "connected" : ""}`}>
          <i aria-hidden />
          {connected ? "Подключено" : "Нет подключения"}
        </span>
      </div>
      {connected && (
        <ul className="account-names">
          {accounts.map((account) => (
            <li key={account.id}>
              <span>{describeConnection(account)}</span>
              <Button
                variant="ghost"
                size="sm"
                disabled={loading}
                aria-label={`Отключить ${describeConnection(account)}`}
                onClick={() => onDisconnect(account)}
              >
                Отключить
              </Button>
            </li>
          ))}
        </ul>
      )}
      <div className="account-action">
        {provider === "spotify" ? (
          <SpotifyLink connected={connected} />
        ) : (
          <Button
            size="sm"
            variant={connected || showToken ? "outline" : "default"}
            aria-expanded={showToken}
            onClick={() => setShowToken((open) => !open)}
          >
            {showToken
              ? "Свернуть"
              : connected
                ? "Добавить аккаунт или токен"
                : "Подключить Яндекс Музыку"}
          </Button>
        )}
      </div>
      {provider === "yandex" && showToken && (
        <YandexForm
          onConnect={() => {
            setShowToken(false);
            onConnect();
          }}
        />
      )}
    </Card>
  );
}

export function Accounts({
  connections,
  loading,
  failure,
  onConnect,
  onDisconnect,
}: {
  connections: Connection[] | null;
  loading: boolean;
  failure: string;
  onConnect: () => void;
  onDisconnect: (account: Connection) => void;
}) {
  return (
    <section className="section" id="accounts" aria-labelledby="accounts-title">
      <div className="section-heading">
        <h2 id="accounts-title">Подключения</h2>
      </div>
      {loading && !connections && (
        <p className="muted" role="status">
          Загружаем подключения…
        </p>
      )}
      {failure && <Notice message={failure} />}
      {connections && (
        <div className="account-grid">
          {(["yandex", "spotify"] as const).map((provider) => (
            <AccountCard
              key={provider}
              provider={provider}
              accounts={connections.filter(
                (connection) => connection.provider === provider,
              )}
              onConnect={onConnect}
              onDisconnect={onDisconnect}
              loading={loading || Boolean(failure)}
            />
          ))}
        </div>
      )}
    </section>
  );
}
