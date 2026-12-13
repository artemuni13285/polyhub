import React, { useEffect, useState } from 'react';
import { ArrowRight, Moon, Sparkles, Sun } from 'lucide-react';
import { fetchAuthConfig, loginUser, quickDemoLogin, registerUser } from '../api';
import { useI18n } from '../i18n';
import type { AuthUser } from '../types';
import { LanguageSwitcher } from './LanguageSwitcher';

interface AuthScreenProps {
  theme: 'dark' | 'light';
  onToggleTheme: () => void;
  onAuthenticated: (user: AuthUser) => void;
}

export const AuthScreen: React.FC<AuthScreenProps> = ({
  theme,
  onToggleTheme,
  onAuthenticated,
}) => {
  const { lang, timezone, t } = useI18n();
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
        if (!cfg.registration_enabled) {
          setMode('login');
        }
      })
      .catch(() => {
        // Default safe posture: keep demo & registration hidden on error
      });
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
      const code = err instanceof Error ? err.message : 'generic';
      setErrorMsg(mapError(code));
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

  const inputClass =
    'glass-input w-full px-3.5 py-2.5 rounded-xl text-sm text-slate-900 dark:text-white placeholder:text-slate-400 dark:placeholder:text-slate-500';

  return (
    <div className="relative z-10 min-h-screen w-full flex flex-col">
      {/* Top Bar Controls — Fixed Height, Never Pushes Content */}
      <header className="h-16 px-4 sm:px-6 flex items-center justify-between shrink-0 relative z-40">
        <div className="flex items-center gap-3 select-none">
          <div className="h-9 w-9 shrink-0 rounded-[22%] overflow-hidden ring-1 ring-slate-900/10 dark:ring-white/15 shadow-[0_8px_20px_-4px_rgba(37,99,235,0.45)] bg-[#070B14]">
            <img
              src="/logo-rounded-128.png?v=2"
              alt="PolyHub"
              width={36}
              height={36}
              className="h-full w-full object-cover block"
            />
          </div>
          <div>
            <div className="text-[16px] font-bold tracking-tight text-slate-900 dark:text-white leading-none">
              PolyHub
            </div>
            <div className="text-[11px] text-slate-600 dark:text-slate-400 leading-none mt-1">
              {t.brandSubtitle}
            </div>
          </div>
        </div>

        <div className="flex items-center gap-2.5">
          <LanguageSwitcher />
          <button
            type="button"
            onClick={onToggleTheme}
            className="glass-control h-9 w-9 rounded-full flex items-center justify-center text-slate-700 dark:text-slate-200 backdrop-blur-xl focus:outline-none"
            aria-label="Theme"
          >
            {theme === 'dark' ? <Sun size={15} className="text-amber-300" /> : <Moon size={15} className="text-blue-600" />}
          </button>
        </div>
      </header>

      {/* Centered Frosted Glass Auth Card */}
      <div className="flex-1 flex items-center justify-center px-4 pb-12 pt-2">
        <div className="glass-card w-full max-w-[440px] p-5 sm:p-8 space-y-6">
          <div className="text-center space-y-1.5">
            <div className="h-16 w-16 mx-auto mb-3 rounded-[22%] overflow-hidden ring-1 ring-slate-900/10 dark:ring-white/15 shadow-[0_14px_34px_-6px_rgba(56,189,248,0.45)] bg-[#070B14]">
              <img
                src="/logo-rounded-512.png?v=2"
                alt="PolyHub"
                width={64}
                height={64}
                className="h-full w-full object-cover block"
              />
            </div>
            <h1 className="text-2xl font-bold tracking-tight text-slate-900 dark:text-white">
              PolyHub
            </h1>
            <p className="text-xs text-slate-600 dark:text-slate-300">
              {t.auth.tagline}
            </p>
          </div>

          {/* Login / Register Switcher (only shown when registration is enabled) */}
          {registrationEnabled && (
            <div className="grid grid-cols-2 gap-1 p-1 rounded-2xl bg-slate-200/70 dark:bg-white/[0.05] border border-slate-300/60 dark:border-white/10 text-xs">
              <button
                type="button"
                onClick={() => {
                  setMode('login');
                  setErrorMsg(null);
                }}
                className={`py-2 rounded-xl font-semibold transition-all focus:outline-none ${
                  mode === 'login'
                    ? 'bg-white dark:bg-blue-600 text-slate-900 dark:text-white shadow-sm'
                    : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-white'
                }`}
              >
                {t.auth.tabLogin}
              </button>
              <button
                type="button"
                onClick={() => {
                  setMode('register');
                  setErrorMsg(null);
                }}
                className={`py-2 rounded-xl font-semibold transition-all focus:outline-none ${
                  mode === 'register'
                    ? 'bg-white dark:bg-blue-600 text-slate-900 dark:text-white shadow-sm'
                    : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-white'
                }`}
              >
                {t.auth.tabRegister}
              </button>
            </div>
          )}

          {errorMsg && (
            <div className="p-3 rounded-xl bg-rose-500/15 border border-rose-400/35 text-xs text-rose-700 dark:text-rose-200">
              {errorMsg}
            </div>
          )}

          <form onSubmit={handleSubmit} className="space-y-4">
            {mode === 'register' && (
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                <div>
                  <label className="block text-xs font-medium text-slate-700 dark:text-slate-200 mb-1.5">
                    {t.auth.firstName}
                  </label>
                  <input
                    type="text"
                    required
                    value={firstName}
                    onChange={(e) => setFirstName(e.target.value)}
                    placeholder="Артём"
                    className={inputClass}
                  />
                </div>
                <div>
                  <label className="block text-xs font-medium text-slate-700 dark:text-slate-200 mb-1.5">
                    {t.auth.lastName}
                  </label>
                  <input
                    type="text"
                    required
                    value={lastName}
                    onChange={(e) => setLastName(e.target.value)}
                    placeholder="Иванов"
                    className={inputClass}
                  />
                </div>
              </div>
            )}

            <div>
              <label className="block text-xs font-medium text-slate-700 dark:text-slate-200 mb-1.5">
                {t.auth.email}
              </label>
              <input
                type="email"
                required
                autoComplete="username"
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                placeholder="name@example.com"
                className={inputClass}
              />
            </div>

            <div>
              <label className="block text-xs font-medium text-slate-700 dark:text-slate-200 mb-1.5">
                {t.auth.password}
              </label>
              <input
                type="password"
                required
                autoComplete={mode === 'login' ? 'current-password' : 'new-password'}
                minLength={6}
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                placeholder="••••••••"
                className={inputClass}
              />
            </div>

            {mode === 'register' && (
              <div>
                <label className="block text-xs font-medium text-slate-700 dark:text-slate-200 mb-1.5">
                  {t.auth.confirmPassword}
                </label>
                <input
                  type="password"
                  required
                  minLength={6}
                  value={confirmPassword}
                  onChange={(e) => setConfirmPassword(e.target.value)}
                  placeholder="••••••••"
                  className={inputClass}
                />
              </div>
            )}

            <button
              type="submit"
              disabled={busy}
              className="w-full py-2.5 px-4 rounded-xl text-sm font-semibold text-white bg-gradient-to-r from-blue-600 via-indigo-600 to-violet-600 hover:from-blue-500 hover:to-violet-500 shadow-[0_12px_28px_-8px_rgba(79,70,229,0.65)] transition-all disabled:opacity-60 flex items-center justify-center gap-2 focus:outline-none"
            >
              <span>
                {busy
                  ? t.auth.submitting
                  : mode === 'login'
                    ? t.auth.loginBtn
                    : t.auth.registerBtn}
              </span>
              {!busy && <ArrowRight size={15} />}
            </button>
          </form>

          {demoEnabled && (
            <>
              {/* Divider */}
              <div className="relative flex items-center justify-center">
                <div className="w-full border-t border-slate-300/70 dark:border-white/10" />
                <span className="px-3 text-[11px] uppercase tracking-wider text-slate-400 dark:text-slate-500 bg-transparent shrink-0">
                  {t.auth.orDivider}
                </span>
                <div className="w-full border-t border-slate-300/70 dark:border-white/10" />
              </div>

              {/* 1-Click Quick Demo Login */}
              <div className="space-y-1.5">
                <button
                  type="button"
                  onClick={handleDemo}
                  disabled={demoBusy}
                  className="glass-control w-full py-2.5 px-4 rounded-xl text-xs font-semibold text-slate-900 dark:text-white flex items-center justify-center gap-2 focus:outline-none disabled:opacity-60"
                >
                  <Sparkles size={14} className="text-sky-500 dark:text-sky-400" />
                  <span>{demoBusy ? t.auth.submitting : t.auth.quickDemoBtn}</span>
                </button>
                <p className="text-[11px] text-center text-slate-500 dark:text-slate-400">
                  {t.auth.quickDemoHint}
                </p>
              </div>
            </>
          )}
        </div>
      </div>
    </div>
  );
};
