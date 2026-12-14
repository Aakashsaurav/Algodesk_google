import { useCallback, useEffect, useState } from 'react';
import { AlertCircle, Check, ExternalLink, X } from 'lucide-react';
import { apiFetch } from '../utils/authClient';
import { formatCredentialSource, type OverviewPayload } from '../types/brokerHub';

interface BrokerReconnectModalProps {
  brokerId: string | null;
  overview: OverviewPayload | null;
  onClose: () => void;
  onRefreshOverview: (refresh?: boolean) => Promise<OverviewPayload | null>;
}

export function BrokerReconnectModal({
  brokerId,
  overview,
  onClose,
  onRefreshOverview,
}: BrokerReconnectModalProps) {
  const [apiKey, setApiKey] = useState('');
  const [apiSecret, setApiSecret] = useState('');
  const [redirectUri, setRedirectUri] = useState('');
  const [analyticsTokenInput, setAnalyticsTokenInput] = useState('');
  const [savingAnalyticsToken, setSavingAnalyticsToken] = useState(false);
  const [credsExpanded, setCredsExpanded] = useState(false);
  const [oauthUrl, setOauthUrl] = useState('');
  const [captureActive, setCaptureActive] = useState(false);
  const [captureStatus, setCaptureStatus] = useState<{
    status: string;
    mode?: string;
    redirectUri?: string;
    message: string;
  } | null>(null);
  const [manualOpen, setManualOpen] = useState(false);
  const [callbackInput, setCallbackInput] = useState('');
  const [modalFeedback, setModalFeedback] = useState<{ type: 'ok' | 'err'; text: string } | null>(null);
  const [exchanging, setExchanging] = useState(false);

  const brokers = overview?.brokers ?? [];
  const activeCreds = brokerId ? overview?.credentials?.[brokerId] : undefined;
  const modalBrokerLabel =
    brokers.find((b) => b.broker_id === brokerId)?.display_name || (brokerId ? brokerId.toUpperCase() : 'Broker');

  useEffect(() => {
    if (!brokerId) return;
    let cancelled = false;
    setCaptureActive(false);
    setCaptureStatus(null);
    setApiKey('');
    setApiSecret('');
    setAnalyticsTokenInput('');
    setOauthUrl('');
    setCallbackInput('');
    setModalFeedback(null);
    setManualOpen(false);

    const hydrate = async () => {
      const fresh = await onRefreshOverview(false);
      if (cancelled) return;
      const creds = fresh?.credentials?.[brokerId] ?? overview?.credentials?.[brokerId];
      const hasAll = Boolean(creds?.has_api_key && creds?.has_api_secret);
      setCredsExpanded(!hasAll);
      setRedirectUri(creds?.redirect_uri || `${window.location.origin}/auth/${brokerId}/callback`);
    };
    void hydrate();
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [brokerId]);

  const handleClose = useCallback(() => {
    if (captureActive && brokerId) {
      void apiFetch(`/api/brokers/${brokerId}/reconnect-cancel`, {
        method: 'POST',
        keepalive: true,
      }).catch(() => {});
    }
    setCaptureActive(false);
    onClose();
  }, [brokerId, captureActive, onClose]);

  const pollCaptureStatus = useCallback(async () => {
    if (!brokerId || !captureActive) return;
    try {
      const res = await apiFetch(`/api/brokers/${brokerId}/reconnect-status`);
      if (!res.ok) return;
      const st = await res.json();
      if (st.status === 'listening' || st.status === 'exchanging') {
        setCaptureStatus({
          status: st.status,
          mode: st.capture_mode,
          redirectUri: st.redirect_uri,
          message: st.message || `Waiting for ${modalBrokerLabel} redirect...`,
        });
      } else if (st.status === 'connected') {
        setCaptureActive(false);
        setCaptureStatus({
          status: 'connected',
          mode: st.capture_mode,
          redirectUri: st.redirect_uri,
          message: st.message || `Connected automatically and verified with ${modalBrokerLabel}.`,
        });
        setModalFeedback({ type: 'ok', text: `Connected and verified against ${modalBrokerLabel} profile API.` });
        await onRefreshOverview(true);
        window.setTimeout(() => onClose(), 800);
      } else if (st.status === 'error' || st.status === 'timeout') {
        setCaptureActive(false);
        setCaptureStatus({
          status: st.status,
          mode: st.capture_mode,
          redirectUri: st.redirect_uri,
          message: st.message || 'Auto-capture did not complete.',
        });
        setManualOpen(true);
      }
    } catch {
      // Transient poll failure; retry on next tick
    }
  }, [brokerId, captureActive, modalBrokerLabel, onClose, onRefreshOverview]);

  useEffect(() => {
    if (!captureActive || !brokerId) return;
    const timer = window.setInterval(() => {
      void pollCaptureStatus();
    }, 900);
    const onMessage = (event: MessageEvent) => {
      if (event?.data?.type === 'algodesk-oauth-captured') {
        void pollCaptureStatus();
      }
    };
    window.addEventListener('message', onMessage);
    return () => {
      window.clearInterval(timer);
      window.removeEventListener('message', onMessage);
    };
  }, [brokerId, captureActive, pollCaptureStatus]);

  const handleSaveAnalyticsToken = async () => {
    if (brokerId !== 'upstox') return;
    if (!analyticsTokenInput.trim()) {
      setModalFeedback({ type: 'err', text: 'Paste your Upstox 1-Year Analytics Token first.' });
      return;
    }
    setSavingAnalyticsToken(true);
    setModalFeedback(null);
    try {
      const res = await apiFetch('/api/brokers/upstox/analytics-token', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ analytics_token: analyticsTokenInput.trim() }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Could not save Analytics Token.');
      setAnalyticsTokenInput('');
      await onRefreshOverview(false);
      const isOk = data.broker?.state === 'CONNECTED';
      setModalFeedback({
        type: isOk ? 'ok' : 'err',
        text:
          data.broker?.message ||
          (isOk
            ? '1-Year Analytics Token saved and verified for Historical Data & WebSocket.'
            : 'Token saved, but broker verification did not pass.'),
      });
    } catch (err) {
      setModalFeedback({
        type: 'err',
        text: err instanceof Error ? err.message : 'Failed to save Analytics Token.',
      });
    } finally {
      setSavingAnalyticsToken(false);
    }
  };

  const handleClearAnalyticsToken = async () => {
    if (brokerId !== 'upstox') return;
    setSavingAnalyticsToken(true);
    setModalFeedback(null);
    try {
      const res = await apiFetch('/api/brokers/upstox/analytics-token', { method: 'DELETE' });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Could not clear Analytics Token.');
      setAnalyticsTokenInput('');
      await onRefreshOverview(false);
      setModalFeedback({
        type: 'ok',
        text: 'Analytics Token removed. Data connection will fall back to daily OAuth when connected.',
      });
    } catch (err) {
      setModalFeedback({
        type: 'err',
        text: err instanceof Error ? err.message : 'Failed to clear Analytics Token.',
      });
    } finally {
      setSavingAnalyticsToken(false);
    }
  };

  const handleSaveCredentials = async () => {
    if (!brokerId) return;
    setModalFeedback(null);
    try {
      const res = await apiFetch(`/api/brokers/${brokerId}/credentials`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          api_key: apiKey.trim(),
          api_secret: apiSecret.trim(),
          redirect_uri: redirectUri.trim() || null,
        }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Credential save failed.');
      await onRefreshOverview(false);
      setCredsExpanded(false);
      setModalFeedback({
        type: 'ok',
        text: `Credentials saved securely. Click Login with ${modalBrokerLabel} (Auto-Capture).`,
      });
    } catch (err) {
      setModalFeedback({
        type: 'err',
        text: err instanceof Error ? err.message : 'Failed to save credentials.',
      });
    }
  };

  const handleStartOAuth = async () => {
    if (!brokerId) return;
    setModalFeedback(null);
    if (apiKey.trim() && apiSecret.trim()) {
      const saveRes = await apiFetch(`/api/brokers/${brokerId}/credentials`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          api_key: apiKey.trim(),
          api_secret: apiSecret.trim(),
          redirect_uri: redirectUri.trim() || null,
        }),
      });
      if (!saveRes.ok) {
        const errBody = await saveRes.json().catch(() => ({}));
        setModalFeedback({ type: 'err', text: errBody.detail || 'Could not save credentials.' });
        return;
      }
      await onRefreshOverview(false);
    }

    try {
      const res = await apiFetch(`/api/brokers/${brokerId}/reconnect`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ redirect_uri: redirectUri.trim() || null }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Could not start OAuth login.');
      if (data.mode === 'needs_credentials') {
        setCredsExpanded(true);
        setModalFeedback({ type: 'err', text: data.message });
        return;
      }
      if (data.login_url) {
        setOauthUrl(data.login_url);
        const httpsHint = String(data.redirect_uri || '').startsWith('https://127.0.0.1')
          ? ' If your browser warns about the self-signed localhost certificate on 127.0.0.1, click Advanced -> Proceed so capture completes automatically.'
          : '';
        setCaptureStatus({
          status: data.capture_mode === 'manual_only' ? 'manual_only' : 'listening',
          mode: data.capture_mode,
          redirectUri: data.redirect_uri,
          message: (data.message || 'Listening for browser callback...') + httpsHint,
        });
        window.open(data.login_url, 'algodesk_oauth_login', 'width=640,height=760');
        if (data.capture_mode === 'manual_only') {
          setManualOpen(true);
        } else {
          setCaptureActive(true);
        }
      }
    } catch (err) {
      setModalFeedback({
        type: 'err',
        text: err instanceof Error ? err.message : 'OAuth launch failed.',
      });
    }
  };

  const handleExchangeCode = async () => {
    if (!brokerId) return;
    if (!callbackInput.trim()) {
      setModalFeedback({ type: 'err', text: 'Paste the redirected callback URL or authorization token first.' });
      return;
    }
    setExchanging(true);
    setModalFeedback(null);
    try {
      const res = await apiFetch(`/api/brokers/${brokerId}/callback-exchange`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          code_or_url: callbackInput.trim(),
          redirect_uri: redirectUri.trim() || null,
        }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Authorization token exchange failed.');
      setCaptureActive(false);
      setCaptureStatus({ status: 'connected', message: `Connected and verified with ${modalBrokerLabel}.` });
      setModalFeedback({ type: 'ok', text: `Connected and verified against ${modalBrokerLabel} profile API.` });
      await onRefreshOverview(true);
      window.setTimeout(() => onClose(), 650);
    } catch (err) {
      setModalFeedback({
        type: 'err',
        text: err instanceof Error ? err.message : 'Token exchange failed.',
      });
    } finally {
      setExchanging(false);
    }
  };

  if (!brokerId) return null;

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/80 p-5"
      role="dialog"
      aria-modal="true"
      aria-labelledby="reconnect-modal-title"
      onClick={(e) => {
        if (e.target === e.currentTarget) handleClose();
      }}
    >
      <div className="max-h-[92vh] w-full max-w-[560px] overflow-y-auto rounded-xl border border-slate-700 bg-[#111827] p-6">
        <div className="mb-5 flex items-center justify-between gap-4">
          <h3 id="reconnect-modal-title" className="text-lg font-semibold text-slate-100">
            Configure &amp; Reconnect {modalBrokerLabel}
          </h3>
          <button
            type="button"
            onClick={handleClose}
            className="inline-flex min-h-[36px] items-center gap-1.5 rounded-lg border border-slate-700 px-3 py-1.5 text-xs font-semibold text-slate-300 hover:bg-slate-800"
          >
            <X className="h-3.5 w-3.5" />
            <span>Close</span>
          </button>
        </div>

        <div className="space-y-4">
          {brokerId === 'upstox' && (
            <div className="space-y-3 rounded-lg border border-slate-700/80 bg-[#0b1120] p-4">
              <div>
                <div className="text-[13px] font-semibold text-slate-100">
                  Analytics Token (1-Year Read-Only Data Connection)
                </div>
                <p className="mt-0.5 text-xs text-slate-400">
                  Powers Historical Candles, Market Quotes &amp; WebSocket streaming for 1 year without daily OAuth login. Live orders still use daily OAuth below.
                </p>
              </div>

              <div className="flex items-baseline justify-between gap-3 border-t border-slate-800 pt-2.5 text-xs">
                <span className="font-semibold text-slate-400">Stored Token</span>
                <span className={`font-mono ${activeCreds?.has_analytics_token ? 'text-emerald-400' : 'text-slate-400'}`}>
                  {activeCreds?.has_analytics_token
                    ? `${activeCreds.analytics_token_preview} (${formatCredentialSource(activeCreds.analytics_token_source)})`
                    : 'Not configured'}
                </span>
              </div>

              <div className="flex items-baseline justify-between gap-3 text-xs">
                <span className="font-semibold text-slate-400">Active Data Auth Mode</span>
                <span className="font-mono text-slate-200">
                  {activeCreds?.data_token_mode === 'analytics_token'
                    ? '1-Year Analytics Token'
                    : activeCreds?.data_token_mode === 'oauth2'
                      ? 'Daily OAuth Fallback'
                      : 'None'}
                </span>
              </div>

              <div>
                <label htmlFor="modal-upstox-analytics-token" className="mb-1.5 block text-xs font-semibold text-slate-300">
                  {activeCreds?.has_analytics_token ? 'Replace Analytics Token' : 'Paste Upstox Analytics Token'}
                </label>
                <input
                  id="modal-upstox-analytics-token"
                  type="password"
                  value={analyticsTokenInput}
                  onChange={(e) => setAnalyticsTokenInput(e.target.value)}
                  placeholder="Generated in Upstox Developer Apps -> Analytics tab"
                  autoComplete="off"
                  className="min-h-[40px] w-full rounded-lg border border-slate-700 bg-[#111827] px-3 py-2 font-mono text-xs text-slate-100 focus:border-sky-400 focus:outline-none"
                />
              </div>

              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex flex-wrap items-center gap-2">
                  <button
                    type="button"
                    onClick={() => void handleSaveAnalyticsToken()}
                    disabled={savingAnalyticsToken}
                    className="min-h-[36px] shrink-0 whitespace-nowrap rounded-lg bg-emerald-500 px-3.5 py-1.5 text-xs font-semibold text-slate-950 transition-colors hover:bg-emerald-400 disabled:opacity-50"
                  >
                    {savingAnalyticsToken ? 'Verifying...' : 'Save & Verify Token'}
                  </button>

                  {activeCreds?.has_analytics_token && (
                    <button
                      type="button"
                      onClick={() => void handleClearAnalyticsToken()}
                      disabled={savingAnalyticsToken}
                      className="min-h-[36px] shrink-0 whitespace-nowrap rounded-lg border border-red-800/70 px-3 py-1.5 text-xs font-semibold text-red-300 transition-colors hover:bg-red-950/50 disabled:opacity-50"
                    >
                      Remove Token
                    </button>
                  )}
                </div>

                <a
                  href="https://upstox.com/developer/api-documentation/analytics-token"
                  target="_blank"
                  rel="noreferrer"
                  className="inline-flex items-center gap-1 font-mono text-[11px] text-sky-400 hover:text-sky-300"
                >
                  <span>Upstox Docs</span>
                  <ExternalLink className="h-3 w-3" />
                </a>
              </div>
            </div>
          )}

          {/* Auto-detected .env / Keychain Configuration */}
          <div className="space-y-2 rounded-lg border border-slate-800 bg-[#0b1120] p-3.5">
            <div className="flex items-center justify-between gap-3">
              <span className="text-[13px] font-semibold text-slate-200">
                OAuth2 Configuration (Daily Session)
              </span>
              <button
                type="button"
                onClick={() => setCredsExpanded((prev) => !prev)}
                className="rounded-md border border-slate-700 px-2.5 py-1 text-xs font-semibold text-slate-300 hover:bg-slate-800"
              >
                {credsExpanded ? 'Hide Inputs' : 'Edit Credentials'}
              </button>
            </div>
            <div className="flex items-baseline justify-between gap-3 text-xs">
              <span className="font-semibold text-slate-400">API Key</span>
              <span className="font-mono text-slate-200">
                {activeCreds?.has_api_key
                  ? `${activeCreds.api_key_preview} (${formatCredentialSource(activeCreds.key_source)})`
                  : 'Missing'}
              </span>
            </div>
            <div className="flex items-baseline justify-between gap-3 text-xs">
              <span className="font-semibold text-slate-400">API Secret</span>
              <span className="font-mono text-slate-200">
                {activeCreds?.has_api_secret
                  ? `Configured (${formatCredentialSource(activeCreds.secret_source)})`
                  : 'Missing'}
              </span>
            </div>
            <div className="flex items-baseline justify-between gap-3 text-xs">
              <span className="font-semibold text-slate-400">Redirect URI</span>
              <span className="font-mono break-all text-right text-slate-200">
                {activeCreds?.redirect_uri
                  ? `${activeCreds.redirect_uri} (${formatCredentialSource(activeCreds.redirect_source)})`
                  : `${redirectUri} (Default)`}
              </span>
            </div>
          </div>

          {credsExpanded && (
            <div className="space-y-3.5 rounded-lg border border-slate-800 bg-[#0b1120]/60 p-4">
              <div>
                <label htmlFor="modal-api-key" className="mb-1.5 block text-[13px] font-semibold text-slate-200">
                  {modalBrokerLabel} API Key
                </label>
                <input
                  id="modal-api-key"
                  type="text"
                  value={apiKey}
                  onChange={(e) => setApiKey(e.target.value)}
                  placeholder={
                    activeCreds?.has_api_key
                      ? `Detected (${activeCreds.api_key_preview}) — enter only to override`
                      : `Enter your ${modalBrokerLabel} API Key`
                  }
                  autoComplete="off"
                  className="min-h-[42px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-3 py-2 text-sm text-slate-100 focus:border-sky-400 focus:outline-none"
                />
              </div>

              <div>
                <label htmlFor="modal-api-secret" className="mb-1.5 block text-[13px] font-semibold text-slate-200">
                  {modalBrokerLabel} API Secret
                </label>
                <input
                  id="modal-api-secret"
                  type="password"
                  value={apiSecret}
                  onChange={(e) => setApiSecret(e.target.value)}
                  placeholder={
                    activeCreds?.has_api_secret
                      ? `Detected in ${formatCredentialSource(activeCreds.secret_source)} — enter only to override`
                      : `Enter your ${modalBrokerLabel} API Secret`
                  }
                  autoComplete="off"
                  className="min-h-[42px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-3 py-2 text-sm text-slate-100 focus:border-sky-400 focus:outline-none"
                />
              </div>

              <div>
                <label htmlFor="modal-redirect-uri" className="mb-1.5 block text-[13px] font-semibold text-slate-200">
                  OAuth Redirect URI
                </label>
                <input
                  id="modal-redirect-uri"
                  type="text"
                  value={redirectUri}
                  onChange={(e) => setRedirectUri(e.target.value)}
                  className="min-h-[42px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-3 py-2 font-mono text-xs text-slate-100 focus:border-sky-400 focus:outline-none"
                />
              </div>

              <button
                type="button"
                onClick={() => void handleSaveCredentials()}
                className="min-h-[38px] shrink-0 whitespace-nowrap rounded-lg border border-slate-700 bg-[#0b1120] px-4 py-2 text-[13px] font-semibold text-slate-200 hover:bg-slate-800"
              >
                Save Credentials
              </button>
            </div>
          )}

          <button
            type="button"
            onClick={() => void handleStartOAuth()}
            className="inline-flex min-h-[42px] w-full items-center justify-center gap-2 whitespace-nowrap rounded-lg bg-sky-400 px-4 py-2 text-sm font-semibold text-sky-950 hover:bg-sky-300"
          >
            <ExternalLink className="h-4 w-4" />
            <span>Login with {modalBrokerLabel} (Auto-Capture)</span>
          </button>

          {brokerId === 'zerodha' && (
            <p className="text-xs leading-relaxed text-slate-400">
              If Kite shows <span className="font-mono text-slate-300">&quot;The user is not enabled for the app&quot;</span>, sign in with the exact Zerodha Client ID linked to this API key (or use an Incognito window) and confirm the app status/subscription is Active on <span className="font-mono text-slate-300">developers.kite.trade</span>.
            </p>
          )}

          {captureStatus && (
            <div className="space-y-1.5 rounded-lg border border-slate-700 bg-[#0b1120] p-3.5">
              <div className="flex items-center gap-2.5 text-[13px] font-semibold text-slate-100">
                <span
                  className={`h-2.5 w-2.5 shrink-0 rounded-full ${
                    captureStatus.status === 'connected'
                      ? 'bg-emerald-600 shadow-[0_0_10px_rgba(22,163,74,0.7)]'
                      : captureStatus.status === 'error' || captureStatus.status === 'timeout'
                        ? 'bg-red-600 shadow-[0_0_10px_rgba(220,38,38,0.65)]'
                        : 'bg-amber-600 shadow-[0_0_10px_rgba(217,119,6,0.7)]'
                  }`}
                  aria-hidden="true"
                />
                <span>
                  {captureStatus.status === 'connected'
                    ? 'Connected automatically'
                    : captureStatus.status === 'exchanging'
                      ? 'Token captured — verifying session...'
                      : captureStatus.status === 'timeout'
                        ? 'Auto-capture timed out'
                        : captureStatus.status === 'error'
                          ? 'Auto-capture failed'
                          : `Listening for ${modalBrokerLabel} browser redirect...`}
                </span>
              </div>
              <p className="text-xs text-slate-400">{captureStatus.message}</p>
              {oauthUrl && (
                <a
                  href={oauthUrl}
                  target="algodesk_oauth_login"
                  rel="noreferrer"
                  className="inline-block font-mono text-[11px] text-sky-400 underline underline-offset-4"
                >
                  Open {modalBrokerLabel} login link (if popup was blocked)
                </a>
              )}
            </div>
          )}

          <hr className="border-slate-800" />

          <details open={manualOpen} onToggle={(e) => setManualOpen((e.currentTarget as HTMLDetailsElement).open)}>
            <summary className="cursor-pointer select-none text-[13px] font-semibold text-slate-400 hover:text-slate-200">
              Manual Fallback: Paste Redirect URL or Authorization Token
            </summary>
            <div className="mt-3 space-y-3">
              <div>
                <label htmlFor="modal-callback-input" className="mb-1.5 block text-[13px] font-semibold text-slate-200">
                  Redirected Callback URL or Token
                </label>
                <input
                  id="modal-callback-input"
                  type="text"
                  value={callbackInput}
                  onChange={(e) => setCallbackInput(e.target.value)}
                  placeholder="Paste full redirected callback URL or bare authorization token"
                  autoComplete="off"
                  className="min-h-[42px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-3 py-2 font-mono text-xs text-slate-100 focus:border-sky-400 focus:outline-none"
                />
                <span className="mt-1.5 block text-xs text-slate-500">
                  Use this only if browser auto-capture is blocked by a browser warning or proxy.
                </span>
              </div>

              <button
                type="button"
                onClick={() => void handleExchangeCode()}
                disabled={exchanging}
                className="min-h-[40px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-4 py-2 text-[13px] font-semibold text-slate-200 hover:bg-slate-800 disabled:opacity-50"
              >
                {exchanging ? 'Exchanging Token...' : 'Exchange Token & Connect'}
              </button>
            </div>
          </details>

          {modalFeedback && (
            <div
              className={`flex items-start gap-2 text-[13px] ${
                modalFeedback.type === 'ok' ? 'text-emerald-400' : 'text-red-400'
              }`}
              role="status"
              aria-live="polite"
            >
              {modalFeedback.type === 'ok' ? (
                <Check className="mt-0.5 h-4 w-4 shrink-0" />
              ) : (
                <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" />
              )}
              <span>{modalFeedback.text}</span>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
