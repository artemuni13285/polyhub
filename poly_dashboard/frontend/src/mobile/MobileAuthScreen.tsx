import React, { useEffect, useState } from 'react';
import { ArrowRight, Monitor, Moon, Sparkles, Sun } from 'lucide-react';
import { fetchAuthConfig, loginUser, quickDemoLogin, registerUser } from '../api';
import { useI18n } from '../i18n';
import type { AuthUser } from '../types';
import { getMobileStrings } from './mobileI18n';

interface MobileAuthScreenProps {
  theme: 'dark' | 'light';
  onToggleTheme: () => void;
  onAuthenticated: (user: AuthUser) => void;
  onSwitchToDesktop: () => void;
}

export const MobileAuthScreen: React.FC<MobileAuthScreenProps> = ({
  theme,
  onToggleTheme,
  onAuthenticated,
  onSwitchToDesktop,
}) => {
  const { lang, timezone, t } = useI18n();
  const ms = getMobileStrings(lang);

  const [mode, setMode] = useState<'login' | 'register'>('login');
  const [firstName, setFirstName] = useState('');
  const [lastName, setLastName] = useState('');
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [confirmPassword, setConfirmPassword] = useState('');
  const [busy, setBusy] = useState(false);
  const [demoBusy, setDemoBusy] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [demoEnabled, setDemoEnabled] = useState(false);
  const [registrationEnabled, setRegistrationEnabled] = useState(false);

  useEffect(() => {
    fetchAuthConfig()
      .then((cfg) => {
        setDemoEnabled(Boolean(cfg.demo_enabled));
        setRegistrationEnabled(Boolean(cfg.registration_enabled));
        if (!cfg.registration_enabled) setMode('login');
      })
      .catch(() => {});
  }, []);

  const mapError = (code: string): string => {
    const errors = t.auth.errors as Record<string, string>;
    return errors[code] || t.auth.errors.generic;
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setErrorMsg(null);
    setBusy(true);
    try {
      if (mode === 'login') {
        const res = await loginUser({ email, password });
        onAuthenticated(res.user);
      } else {
        if (password !== confirmPassword) {
          setErrorMsg(t.auth.errors.password_mismatch);
          setBusy(false);
          return;
        }
        const res = await registerUser({
          first_name: firstName,
          last_name: lastName,
          email,
          password,
          confirm_password: confirmPassword,
          language: lang,
          timezone,
        });
        onAuthenticated(res.user);
      }
    } catch (err) {
      setErrorMsg(mapError(err instanceof Error ? err.message : 'generic'));
    } finally {
      setBusy(false);
    }
  };

  const handleDemo = async () => {
    setErrorMsg(null);
    setDemoBusy(true);
    try {
      const res = await quickDemoLogin();
      onAuthenticated(res.user);
    } catch (err) {
      setErrorMsg(mapError(err instanceof Error ? err.message : 'generic'));
    } finally {
      setDemoBusy(false);
    }
  };

  return (
    <div className="min-h-[100dvh] flex flex-col px-4 pb-8" style={{ paddingTop: 'max(16px, env(safe-area-inset-top, 16px))' }}>
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-2.5">
          <div className="h-9 w-9 rounded-[22%] overflow-hidden bg-[#070B14] ring-1 ring-white/10">
            <img src="/logo-rounded-128.png?v=2" alt="PolyHub" className="h-full w-full object-cover" />
          </div>
          <div>
            <div className="text-sm font-bold leading-none">PolyHub</div>
            <div className="text-[11px] m-text-muted mt-0.5">{t.brandSubtitle}</div>
          </div>
        </div>

        <button
          type="button"
          onClick={onToggleTheme}
          className="h-9 w-9 rounded-full m-tile flex items-center justify-center"
          aria-label="Theme"
        >
          {theme === 'dark' ? <Sun size={16} className="text-amber-400" /> : <Moon size={16} className="text-blue-600" />}
        </button>
      </div>

      <div className="flex-1 flex flex-col justify-center max-w-[420px] w-full mx-auto py-8">
        <div className="m-card p-6 space-y-5">
          <div className="text-center space-y-1.5">
            <div className="h-14 w-14 mx-auto rounded-[24%] overflow-hidden bg-[#070B14] shadow-md">
              <img src="/logo-rounded-512.png?v=2" alt="PolyHub" className="h-full w-full object-cover" />
            </div>
            <h1 className="text-2xl font-extrabold tracking-tight">PolyHub</h1>
            <p className="text-xs m-text-muted">{t.auth.tagline}</p>
          </div>

          {registrationEnabled && (
            <div className="m-segment w-full grid grid-cols-2 text-xs">
              <button
                type="button"
                onClick={() => {
                  setMode('login');
                  setErrorMsg(null);
                }}
                className={`m-segment-btn py-2 ${mode === 'login' ? 'm-segment-btn-active' : ''}`}
              >
                {t.auth.tabLogin}
              </button>
              <button
                type="button"
                onClick={() => {
                  setMode('register');
                  setErrorMsg(null);
                }}
                className={`m-segment-btn py-2 ${mode === 'register' ? 'm-segment-btn-active' : ''}`}
              >
                {t.auth.tabRegister}
              </button>
            </div>
          )}

          {errorMsg && (
            <div className="p-3 rounded-xl m-pill-neg text-xs font-medium">{errorMsg}</div>
          )}

          <form onSubmit={handleSubmit} className="space-y-3.5">
            {mode === 'register' && (
              <div className="grid grid-cols-2 gap-2.5">
                <input
                  type="text"
                  required
                  value={firstName}
                  onChange={(e) => setFirstName(e.target.value)}
                  placeholder={t.auth.firstName}
                  className="m-input"
                />
                <input
                  type="text"
                  required
                  value={lastName}
                  onChange={(e) => setLastName(e.target.value)}
                  placeholder={t.auth.lastName}
                  className="m-input"
                />
              </div>
            )}

            <div>
              <label className="block text-xs font-medium m-text-sec mb-1">{t.auth.email}</label>
              <input
                type="email"
                required
                autoComplete="username"
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                placeholder="name@example.com"
                className="m-input"
              />
            </div>

            <div>
              <label className="block text-xs font-medium m-text-sec mb-1">{t.auth.password}</label>
              <input
                type="password"
                required
                autoComplete={mode === 'login' ? 'current-password' : 'new-password'}
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                placeholder="••••••••"
                className="m-input"
              />
            </div>

            {mode === 'register' && (
              <div>
                <label className="block text-xs font-medium m-text-sec mb-1">
                  {t.auth.confirmPassword}
                </label>
                <input
                  type="password"
                  required
                  autoComplete="new-password"
                  value={confirmPassword}
                  onChange={(e) => setConfirmPassword(e.target.value)}
                  placeholder="••••••••"
                  className="m-input"
                />
              </div>
            )}

            <button
              type="submit"
              disabled={busy}
              className="w-full py-3.5 rounded-2xl text-sm font-bold text-white bg-blue-600 active:scale-[0.99] transition-all flex items-center justify-center gap-2 disabled:opacity-60"
            >
              <span>{mode === 'login' ? t.auth.loginBtn : t.auth.registerBtn}</span>
              <ArrowRight size={16} />
            </button>
          </form>

          {demoEnabled && (
            <button
              type="button"
              disabled={demoBusy}
              onClick={handleDemo}
              className="w-full py-3 rounded-2xl text-xs font-semibold m-tile flex items-center justify-center gap-1.5"
            >
              <Sparkles size={14} className="text-blue-500" />
              <span>{t.auth.quickDemoBtn}</span>
            </button>
          )}
        </div>

        <button
          type="button"
          onClick={onSwitchToDesktop}
          className="mt-5 mx-auto inline-flex items-center gap-1.5 text-xs font-medium m-text-muted py-2 px-3 rounded-full"
        >
          <Monitor size={13} />
          <span>{ms.more.openDesktop}</span>
        </button>
      </div>
    </div>
  );
};
