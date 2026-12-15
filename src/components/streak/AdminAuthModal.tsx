import { useEffect, useState } from 'react';
import { Lock, ShieldCheck, ShieldAlert, Unlock, X } from 'lucide-react';
import {
  claimAdminPasscode,
  clearSessionToken,
  fetchSecurityStatus,
  hasSessionToken,
  loginAdmin,
  type SecurityStatus,
} from '../../utils/authClient';

interface AdminAuthModalProps {
  open: boolean;
  securityStatus: SecurityStatus | null;
  promptReason?: string;
  required?: boolean;
  onClose: () => void;
  onAuthenticated: (nextStatus: SecurityStatus | null) => void;
}

export function AdminAuthModal({
  open,
  securityStatus,
  promptReason,
  required = false,
  onClose,
  onAuthenticated,
}: AdminAuthModalProps) {
  const [localStatus, setLocalStatus] = useState<SecurityStatus | null>(securityStatus);
  const [passcode, setPasscode] = useState('');
  const [confirmPasscode, setConfirmPasscode] = useState('');
  const [bootstrapCode, setBootstrapCode] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [success, setSuccess] = useState('');

  useEffect(() => {
    if (securityStatus) {
      setLocalStatus(securityStatus);
    }
  }, [securityStatus]);

  useEffect(() => {
    if (!open) return;
    setError('');
    setSuccess('');
    if (securityStatus) {
      setLocalStatus(securityStatus);
      return;
    }
    let cancelled = false;
    void fetchSecurityStatus().then((fresh) => {
      if (!cancelled && fresh) {
        setLocalStatus(fresh);
      }
    });
    return () => {
      cancelled = true;
    };
  }, [open, securityStatus]);

  if (!open) return null;

  const effectiveStatus = localStatus ?? securityStatus;
  const needsClaim = Boolean(effectiveStatus?.needs_claim);
  const bootstrapRequired = Boolean(needsClaim && effectiveStatus?.bootstrap_required);
  const unlocked = hasSessionToken();
  const liveEnabled = Boolean(effectiveStatus?.live_trading_enabled);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError('');
    setSuccess('');

    if (needsClaim) {
      if (bootstrapRequired && !bootstrapCode.trim()) {
        setError('Enter the one-time server bootstrap code from startup logs or data/.bootstrap_code.');
        return;
      }
      if (passcode.trim().length < 6) {
        setError('Passcode must be at least 6 characters.');
        return;
      }
      if (passcode !== confirmPasscode) {
        setError('Passcodes do not match.');
        return;
      }
      setBusy(true);
      try {
        const res = await claimAdminPasscode(passcode, bootstrapCode);
        if (!res.ok) {
          setError(res.detail || 'Could not claim admin passcode.');
          return;
        }
        setPasscode('');
        setConfirmPasscode('');
        setBootstrapCode('');
        if (res.status) setLocalStatus(res.status);
        setSuccess('Admin passcode saved on server and session unlocked.');
        onAuthenticated(res.status || null);
        window.setTimeout(() => {
          setSuccess('');
          onClose();
        }, 350);
      } finally {
        setBusy(false);
      }
      return;
    }

    if (!passcode.trim()) {
      setError('Enter your admin passcode or API token.');
      return;
    }

    setBusy(true);
    try {
      const res = await loginAdmin(passcode);
      if (!res.ok) {
        setError(res.detail || 'Invalid credentials.');
        return;
      }
      setPasscode('');
      if (res.status) setLocalStatus(res.status);
      setSuccess('Session unlocked in memory.');
      onAuthenticated(res.status || null);
      window.setTimeout(() => {
        setSuccess('');
        onClose();
      }, 250);
    } finally {
      setBusy(false);
    }
  };

  const handleSignOut = () => {
    clearSessionToken();
    setSuccess('Session token cleared from browser memory.');
    onAuthenticated(effectiveStatus);
  };

  return (
    <div
      className={
        required
          ? 'flex min-h-screen flex-col items-center justify-center bg-[#0b1120] p-4 text-slate-100'
          : 'fixed inset-0 z-50 flex items-center justify-center bg-slate-950/80 p-4 backdrop-blur-sm'
      }
    >
      {required && (
        <div className="mb-5 flex items-center gap-2">
          <span className="text-xl font-bold tracking-tight text-slate-100">AlgoDesk</span>
          <span className="font-mono text-xs font-semibold uppercase tracking-wider text-sky-400">
            PRO
          </span>
        </div>
      )}
      <div className="w-full max-w-md rounded-xl border border-slate-700 bg-[#111827] shadow-2xl">
        <div className="flex items-center justify-between border-b border-slate-800 px-5 py-4">
          <div className="flex items-center gap-2">
            {unlocked ? (
              <Unlock className="h-4 w-4 text-emerald-400" />
            ) : (
              <Lock className="h-4 w-4 text-sky-400" />
            )}
            <h3 className="text-sm font-semibold text-slate-100">
              {needsClaim
                ? 'Set Operator Admin Passcode'
                : required
                  ? 'Operator Sign In'
                  : 'Operator Session & Safety Lock'}
            </h3>
          </div>
          {!required && (
            <button
              type="button"
              onClick={onClose}
              className="text-slate-400 hover:text-slate-100"
              aria-label="Close security modal"
            >
              <X className="h-4 w-4" />
            </button>
          )}
        </div>

        <form onSubmit={(e) => void handleSubmit(e)} className="space-y-4 p-5 text-xs">
          {/* Live Trading Master Switch Banner */}
          <div
            className={`flex items-start gap-2.5 rounded-lg border px-3.5 py-2.5 ${
              liveEnabled
                ? 'border-emerald-800/70 bg-emerald-950/30 text-emerald-200'
                : 'border-amber-800/70 bg-amber-950/30 text-amber-200'
            }`}
          >
            {liveEnabled ? (
              <ShieldCheck className="mt-0.5 h-4 w-4 shrink-0 text-emerald-400" />
            ) : (
              <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0 text-amber-400" />
            )}
            <div>
              <div className="font-semibold">
                {liveEnabled
                  ? 'Live Broker Trading ENABLED on Server'
                  : 'Live Broker Trading LOCKED (Safe Default)'}
              </div>
              <p className="mt-0.5 text-[11px] opacity-85">
                {liveEnabled
                  ? 'Real-money orders are allowed after passing Kill Switch, Risk Limits, and Preflight gates.'
                  : 'Paper trading & 1-click alerts work normally. Set ALGODESK_ENABLE_LIVE_TRADING=true in server .env to unlock real orders.'}
              </p>
            </div>
          </div>

          {promptReason && (
            <div className="rounded-lg border border-sky-800/70 bg-sky-950/40 px-3 py-2 text-sky-200">
              {promptReason}
            </div>
          )}

          {needsClaim ? (
            <p className="text-slate-400">
              Claim this AlgoDesk server by setting a local operator passcode (minimum 6 characters).
              The passcode is stored server-side as a salted hash, and your session token stays strictly in browser memory.
            </p>
          ) : (
            <p className="text-slate-400">
              {effectiveStatus?.has_env_token
                ? 'Enter your configured ALGODESK_API_TOKEN (or operator passcode) to unlock protected trading, risk, and plugin controls.'
                : 'Enter your operator passcode to unlock protected trading, risk, and plugin controls.'}
            </p>
          )}

          {bootstrapRequired && (
            <div>
              <label className="mb-1.5 block font-semibold text-slate-300">
                Server Bootstrap Code
              </label>
              <input
                type="text"
                value={bootstrapCode}
                onChange={(e) => setBootstrapCode(e.target.value)}
                placeholder="From server console or data/.bootstrap_code"
                className="min-h-[38px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-3 font-mono text-xs text-slate-100 focus:border-sky-400 focus:outline-none"
              />
            </div>
          )}

          <div>
            <label className="mb-1.5 block font-semibold text-slate-300">
              {needsClaim ? 'New Operator Passcode' : effectiveStatus?.has_env_token ? 'API Token or Passcode' : 'Operator Passcode'}
            </label>
            <input
              type="password"
              value={passcode}
              onChange={(e) => setPasscode(e.target.value)}
              autoFocus={!bootstrapRequired}
              placeholder={needsClaim ? 'At least 6 characters' : 'Enter passcode or token'}
              className="min-h-[38px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-3 font-mono text-xs text-slate-100 focus:border-sky-400 focus:outline-none"
            />
          </div>

          {needsClaim && (
            <div>
              <label className="mb-1.5 block font-semibold text-slate-300">Confirm Passcode</label>
              <input
                type="password"
                value={confirmPasscode}
                onChange={(e) => setConfirmPasscode(e.target.value)}
                placeholder="Re-enter passcode"
                className="min-h-[38px] w-full rounded-lg border border-slate-700 bg-[#0b1120] px-3 font-mono text-xs text-slate-100 focus:border-sky-400 focus:outline-none"
              />
            </div>
          )}

          {error && (
            <div className="rounded-lg border border-red-900 bg-red-950/40 px-3 py-2 text-red-200">
              {error}
            </div>
          )}
          {success && (
            <div className="rounded-lg border border-emerald-800 bg-emerald-950/40 px-3 py-2 text-emerald-200">
              {success}
            </div>
          )}

          <div className="flex items-center justify-between gap-2 pt-1">
            {unlocked ? (
              <button
                type="button"
                onClick={handleSignOut}
                className="min-h-[36px] rounded-lg border border-slate-700 px-3 font-semibold text-slate-300 hover:border-red-500 hover:text-red-300"
              >
                Lock Session
              </button>
            ) : (
              <span className="text-[11px] text-slate-500">Token held in memory only</span>
            )}
            <div className="flex items-center gap-2">
              {!required && (
                <button
                  type="button"
                  onClick={onClose}
                  className="min-h-[36px] rounded-lg border border-slate-700 px-4 font-semibold text-slate-300 hover:text-slate-100"
                >
                  Close
                </button>
              )}
              <button
                type="submit"
                disabled={busy}
                className="min-h-[36px] rounded-lg bg-sky-500 px-4 font-semibold text-slate-950 hover:bg-sky-400 disabled:opacity-50"
              >
                {busy ? 'Verifying...' : needsClaim ? 'Claim & Unlock' : 'Unlock'}
              </button>
            </div>
          </div>
        </form>
      </div>
    </div>
  );
}

interface OperatorAuthGateProps {
  authReady: boolean;
  securityStatus: SecurityStatus | null;
  securityStatusError: string | null;
  promptReason: string;
  onRetry: () => void;
  onAuthenticated: (nextStatus: SecurityStatus | null) => void;
}

export function OperatorAuthGate({
  authReady,
  securityStatus,
  securityStatusError,
  promptReason,
  onRetry,
  onAuthenticated,
}: OperatorAuthGateProps) {
  if (!authReady) {
    return (
      <div className="flex min-h-screen flex-col items-center justify-center gap-3 bg-[#0b1120] p-6 text-slate-100">
        <div className="flex items-center gap-2">
          <span className="text-xl font-bold tracking-tight">AlgoDesk</span>
          <span className="font-mono text-xs font-semibold uppercase tracking-wider text-sky-400">
            PRO
          </span>
        </div>
        <p className="text-xs text-slate-400">Checking operator session...</p>
      </div>
    );
  }

  if (!securityStatus) {
    return (
      <div className="flex min-h-screen flex-col items-center justify-center bg-[#0b1120] p-6 text-slate-100">
        <div className="mb-5 flex items-center gap-2">
          <span className="text-xl font-bold tracking-tight">AlgoDesk</span>
          <span className="font-mono text-xs font-semibold uppercase tracking-wider text-sky-400">
            PRO
          </span>
        </div>
        <div className="w-full max-w-md space-y-4 rounded-xl border border-red-900/70 bg-[#111827] p-6 shadow-2xl">
          <div className="flex items-center gap-2 text-red-300">
            <ShieldAlert className="h-4 w-4 shrink-0" />
            <h2 className="text-sm font-semibold">Server Security Handshake Failed</h2>
          </div>
          <p className="text-xs leading-relaxed text-slate-300">
            {securityStatusError ||
              'Unable to reach /api/security/status. Access stays locked until the server responds cleanly.'}
          </p>
          <button
            type="button"
            onClick={onRetry}
            className="inline-flex min-h-[36px] items-center gap-2 rounded-lg bg-sky-500 px-4 text-xs font-semibold text-slate-950 hover:bg-sky-400"
          >
            Retry Connection
          </button>
        </div>
      </div>
    );
  }

  return (
    <AdminAuthModal
      open
      required
      securityStatus={securityStatus}
      promptReason={
        promptReason ||
        (securityStatus.needs_claim
          ? 'Set your operator admin passcode to unlock AlgoDesk.'
          : 'Sign in with your admin passcode or ALGODESK_API_TOKEN to open AlgoDesk.')
      }
      onClose={() => {
        // Required sign-in gate stays open until authenticated
      }}
      onAuthenticated={onAuthenticated}
    />
  );
}
