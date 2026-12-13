import React, { useEffect, useMemo, useState } from 'react';
import {
  ArrowRight,
  Check,
  CheckCircle2,
  Copy,
  Crown,
  KeyRound,
  Laptop,
  LogOut,
  Shield,
  ShieldCheck,
  User,
  X,
} from 'lucide-react';
import {
  changeUserPassword,
  fetchUserSessions,
  revokeOtherSessions,
  updateUserProfile,
} from '../api';
import {
  LANGUAGE_OPTIONS,
  TIMEZONE_OPTIONS,
  isValidLang,
  useI18n,
} from '../i18n';
import type { AuthSessionItem, AuthUser } from '../types';
import { fmtTimestamp } from '../utils/format';

interface AccountScreenProps {
  user: AuthUser;
  initialTab?: 'profile' | 'security';
  onUserUpdated: (user: AuthUser) => void;
  onOpenPricing: () => void;
  onLogout: () => void;
}

const DEMO_SECRET_KEY = 'JBSW Y3DP EHPK 3PXP polyhub';
const DEMO_RECOVERY_CODES = [
  'PH84-291A',
  'PH31-774C',
  'PH90-118F',
  'PH52-603E',
];

function computePasswordStrength(pw: string): number {
  if (!pw) return 0;
  let score = 0;
  if (pw.length >= 6) score += 1;
  if (pw.length >= 10) score += 1;
  if (/[A-Z]/.test(pw) && /[a-z]/.test(pw)) score += 1;
  if (/\d/.test(pw) && /[^A-Za-z0-9]/.test(pw)) score += 1;
  return Math.min(4, Math.max(1, score));
}

export const AccountScreen: React.FC<AccountScreenProps> = ({
  user,
  initialTab = 'profile',
  onUserUpdated,
  onOpenPricing,
  onLogout,
}) => {
  const { t, setLang, setTimezone } = useI18n();
  const [tab, setTab] = useState<'profile' | 'security'>(initialTab);

  useEffect(() => {
    setTab(initialTab);
  }, [initialTab]);

  // Profile form state
  const [firstName, setFirstName] = useState(user.first_name);
  const [lastName, setLastName] = useState(user.last_name);
  const [email, setEmail] = useState(user.email);
  const [language, setLanguage] = useState(user.language);
  const [tz, setTz] = useState(user.timezone || 'Asia/Tomsk');
  const [profileBusy, setProfileBusy] = useState(false);
  const [profileNotice, setProfileNotice] = useState<string | null>(null);
  const [profileError, setProfileError] = useState<string | null>(null);

  useEffect(() => {
    setFirstName(user.first_name);
    setLastName(user.last_name);
    setEmail(user.email);
    setLanguage(user.language);
    setTz(user.timezone || 'Asia/Tomsk');
  }, [user]);

  // Password form state
  const [currentPassword, setCurrentPassword] = useState('');
  const [newPassword, setNewPassword] = useState('');
  const [confirmNewPassword, setConfirmNewPassword] = useState('');
  const [pwBusy, setPwBusy] = useState(false);
  const [pwNotice, setPwNotice] = useState<string | null>(null);
  const [pwError, setPwError] = useState<string | null>(null);

  // 2FA state
  const [twoFaModalOpen, setTwoFaModalOpen] = useState(false);
  const [twoFaBusy, setTwoFaBusy] = useState(false);
  const [copiedKey, setCopiedKey] = useState(false);

  // Sessions state
  const [sessions, setSessions] = useState<AuthSessionItem[]>([]);
  const [sessionsNotice, setSessionsNotice] = useState<string | null>(null);
  const [revokeBusy, setRevokeBusy] = useState(false);

  useEffect(() => {
    if (tab === 'security') {
      fetchUserSessions()
        .then((res) => setSessions(res.sessions))
        .catch(() => {});
    }
  }, [tab]);

  const mapError = (code: string): string => {
    const errors = t.auth.errors as Record<string, string>;
    return errors[code] || t.auth.errors.generic;
  };

  const handleSaveProfile = async (e: React.FormEvent) => {
    e.preventDefault();
    setProfileBusy(true);
    setProfileNotice(null);
    setProfileError(null);
    try {
      const res = await updateUserProfile({
        first_name: firstName,
        last_name: lastName,
        email,
        language,
        timezone: tz,
      });
      onUserUpdated(res.user);
      if (isValidLang(res.user.language)) setLang(res.user.language);
      setTimezone(res.user.timezone);
      setProfileNotice(t.account.savedSuccess);
    } catch (err) {
      setProfileError(mapError(err instanceof Error ? err.message : 'generic'));
    } finally {
      setProfileBusy(false);
    }
  };

  const handleChangePassword = async (e: React.FormEvent) => {
    e.preventDefault();
    setPwNotice(null);
    setPwError(null);
    if (newPassword !== confirmNewPassword) {
      setPwError(t.auth.errors.password_mismatch);
      return;
    }
    setPwBusy(true);
    try {
      await changeUserPassword({
        current_password: currentPassword,
        new_password: newPassword,
        confirm_password: confirmNewPassword,
      });
      setCurrentPassword('');
      setNewPassword('');
      setConfirmNewPassword('');
      setPwNotice(t.account.passwordUpdated);
    } catch (err) {
      setPwError(mapError(err instanceof Error ? err.message : 'generic'));
    } finally {
      setPwBusy(false);
    }
  };

  const handleSetTwoFa = async (enabled: boolean) => {
    setTwoFaBusy(true);
    try {
      const res = await updateUserProfile({ two_factor_enabled: enabled });
      onUserUpdated(res.user);
      setTwoFaModalOpen(false);
    } finally {
      setTwoFaBusy(false);
    }
  };

  const handleRevokeOthers = async () => {
    setRevokeBusy(true);
    setSessionsNotice(null);
    try {
      const res = await revokeOtherSessions();
      setSessions(res.sessions);
      setSessionsNotice(t.account.revokedSuccess);
    } finally {
      setRevokeBusy(false);
    }
  };

  const strength = useMemo(() => computePasswordStrength(newPassword), [newPassword]);
  const strengthMeta = [
    { label: '', color: 'bg-slate-400' },
    { label: t.account.strengthWeak, color: 'bg-rose-500' },
    { label: t.account.strengthFair, color: 'bg-amber-400' },
    { label: t.account.strengthGood, color: 'bg-sky-400' },
    { label: t.account.strengthStrong, color: 'bg-emerald-400' },
  ][strength];

  const inputClass =
    'glass-input w-full px-3.5 py-2.5 rounded-xl text-sm text-slate-900 dark:text-white placeholder:text-slate-400 dark:placeholder:text-slate-500';

  const selectClass =
    'glass-input w-full px-3.5 py-2.5 rounded-xl text-sm bg-white/80 dark:bg-[#0c101c] text-slate-900 dark:text-white';

  const initials = `${user.first_name.charAt(0)}${user.last_name.charAt(0)}`.toUpperCase() || 'A';

  return (
    <div className="space-y-6 max-w-5xl">
      {/* Account Identity Header + Tab Switcher */}
      <section className="glass-card p-6 flex flex-col sm:flex-row sm:items-center justify-between gap-4">
        <div className="flex items-center gap-4 min-w-0">
          <div className="h-14 w-14 rounded-2xl bg-gradient-to-br from-sky-400 via-blue-600 to-fuchsia-600 text-white text-lg font-bold flex items-center justify-center shadow-[0_12px_28px_-6px_rgba(79,70,229,0.65)] shrink-0">
            {initials}
          </div>
          <div className="min-w-0">
            <h2 className="text-lg font-bold text-slate-900 dark:text-white truncate">
              {user.first_name} {user.last_name}
            </h2>
            <p className="text-xs text-slate-500 dark:text-slate-400 truncate mt-0.5">
              {user.email} ·{' '}
              <span className="font-semibold text-blue-600 dark:text-sky-400">
                {user.plan_name}
              </span>
            </p>
          </div>
        </div>

        <div className="inline-flex items-center p-1 rounded-2xl bg-slate-200/70 dark:bg-white/[0.05] border border-slate-300/60 dark:border-white/10 text-xs self-start sm:self-auto">
          <button
            type="button"
            onClick={() => setTab('profile')}
            className={`inline-flex items-center gap-1.5 px-4 py-2 rounded-xl font-semibold transition-all focus:outline-none ${
              tab === 'profile'
                ? 'bg-white dark:bg-blue-600 text-slate-900 dark:text-white shadow-sm'
                : 'text-slate-600 dark:text-slate-300 hover:text-slate-900 dark:hover:text-white'
            }`}
          >
            <User size={14} />
            <span>{t.account.tabProfile}</span>
          </button>
          <button
            type="button"
            onClick={() => setTab('security')}
            className={`inline-flex items-center gap-1.5 px-4 py-2 rounded-xl font-semibold transition-all focus:outline-none ${
              tab === 'security'
                ? 'bg-white dark:bg-blue-600 text-slate-900 dark:text-white shadow-sm'
                : 'text-slate-600 dark:text-slate-300 hover:text-slate-900 dark:hover:text-white'
            }`}
          >
            <Shield size={14} />
            <span>{t.account.tabSecurity}</span>
          </button>
        </div>
      </section>

      {tab === 'profile' ? (
        <div className="grid grid-cols-1 lg:grid-cols-12 gap-6 items-start">
          {/* Profile Form */}
          <form onSubmit={handleSaveProfile} className="lg:col-span-8 glass-card p-6 space-y-5">
            <div>
              <h3 className="text-base font-bold text-slate-900 dark:text-white">
                {t.account.profileTitle}
              </h3>
              <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5">
                {t.account.profileSubtitle}
              </p>
            </div>

            {profileNotice && (
              <div className="p-3 rounded-xl bg-emerald-500/15 border border-emerald-400/35 text-xs text-emerald-700 dark:text-emerald-300 flex items-center gap-2">
                <CheckCircle2 size={15} />
                <span>{profileNotice}</span>
              </div>
            )}

            {profileError && (
              <div className="p-3 rounded-xl bg-rose-500/15 border border-rose-400/35 text-xs text-rose-700 dark:text-rose-200">
                {profileError}
              </div>
            )}

            <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
              <div>
                <label className="block text-xs font-medium text-slate-700 dark:text-slate-200 mb-1.5">
                  {t.auth.firstName}
                </label>
                <input
                  type="text"
                  required
                  value={firstName}
                  onChange={(e) => setFirstName(e.target.value)}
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
                  className={inputClass}
                />
              </div>
            </div>

            <div>
              <label className="block text-xs font-medium text-slate-700 dark:text-slate-200 mb-1.5">
                {t.auth.email}
              </label>
              <input
                type="email"
                required
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                className={inputClass}
              />
            </div>

            <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
              <div>
                <label className="block text-xs font-medium text-slate-700 dark:text-slate-200 mb-1.5">
                  {t.account.languageLabel}
                </label>
                <select
                  value={language}
                  onChange={(e) => setLanguage(e.target.value)}
                  className={selectClass}
                >
                  {LANGUAGE_OPTIONS.map((opt) => (
                    <option key={opt.code} value={opt.code}>
                      {opt.short} — {opt.nativeName}
                    </option>
                  ))}
                </select>
              </div>

              <div>
                <label className="block text-xs font-medium text-slate-700 dark:text-slate-200 mb-1.5">
                  {t.account.timezoneLabel}
                </label>
                <select
                  value={tz}
                  onChange={(e) => setTz(e.target.value)}
                  className={selectClass}
                >
                  {TIMEZONE_OPTIONS.map((opt) => (
                    <option key={opt.value} value={opt.value}>
                      {opt.label}
                    </option>
                  ))}
                </select>
              </div>
            </div>

            <div className="pt-2 flex justify-end">
              <button
                type="submit"
                disabled={profileBusy}
                className="px-5 py-2.5 rounded-xl text-xs font-semibold text-white bg-gradient-to-r from-blue-600 via-indigo-600 to-fuchsia-600 hover:from-blue-500 hover:to-fuchsia-500 shadow-[0_10px_28px_-6px_rgba(79,70,229,0.65)] transition-all disabled:opacity-60 focus:outline-none"
              >
                {profileBusy ? t.account.saving : t.account.saveChanges}
              </button>
            </div>
          </form>

          {/* Compact Current Plan Card */}
          <div className="lg:col-span-4 glass-card p-6 space-y-4">
            <div className="flex items-center gap-2.5">
              <div className="h-10 w-10 rounded-xl bg-blue-500/15 border border-blue-400/30 text-blue-600 dark:text-sky-400 flex items-center justify-center">
                <Crown size={18} />
              </div>
              <div>
                <div className="text-xs text-slate-500 dark:text-slate-400">
                  {t.account.currentPlanTitle}
                </div>
                <div className="text-base font-bold text-slate-900 dark:text-white">
                  {user.plan_name}
                </div>
              </div>
            </div>
            <p className="text-xs text-slate-500 dark:text-slate-400 leading-relaxed">
              {t.account.currentPlanSubtitle}
            </p>
            <button
              type="button"
              onClick={onOpenPricing}
              className="glass-control w-full py-2.5 px-4 rounded-xl text-xs font-semibold text-slate-900 dark:text-white flex items-center justify-center gap-1.5 focus:outline-none"
            >
              <span>{t.account.goToPricing}</span>
              <ArrowRight size={14} />
            </button>
          </div>
        </div>
      ) : (
        <div className="space-y-6">
          <div className="grid grid-cols-1 lg:grid-cols-12 gap-6 items-start">
            {/* Password Change Card */}
            <form onSubmit={handleChangePassword} className="lg:col-span-7 glass-card p-6 space-y-4">
              <div className="flex items-center gap-2.5">
                <div className="h-9 w-9 rounded-xl bg-blue-500/15 border border-blue-400/30 text-blue-600 dark:text-sky-400 flex items-center justify-center">
                  <KeyRound size={17} />
                </div>
                <div>
                  <h3 className="text-base font-bold text-slate-900 dark:text-white">
                    {t.account.passwordTitle}
                  </h3>
                  <p className="text-xs text-slate-500 dark:text-slate-400">
                    {t.account.passwordSubtitle}
                  </p>
                </div>
              </div>

              {pwNotice && (
                <div className="p-3 rounded-xl bg-emerald-500/15 border border-emerald-400/35 text-xs text-emerald-700 dark:text-emerald-300 flex items-center gap-2">
                  <CheckCircle2 size={15} />
                  <span>{pwNotice}</span>
                </div>
              )}

              {pwError && (
                <div className="p-3 rounded-xl bg-rose-500/15 border border-rose-400/35 text-xs text-rose-700 dark:text-rose-200">
                  {pwError}
                </div>
              )}

              <div>
                <label className="block text-xs font-medium text-slate-700 dark:text-slate-200 mb-1.5">
                  {t.account.currentPassword}
                </label>
                <input
                  type="password"
                  required
                  value={currentPassword}
                  onChange={(e) => setCurrentPassword(e.target.value)}
                  placeholder="••••••••"
                  className={inputClass}
                />
              </div>

              <div className="grid grid-cols-1 sm:grid-cols-2 gap-3.5">
                <div>
                  <label className="block text-xs font-medium text-slate-700 dark:text-slate-200 mb-1.5">
                    {t.account.newPassword}
                  </label>
                  <input
                    type="password"
                    required
                    minLength={6}
                    value={newPassword}
                    onChange={(e) => setNewPassword(e.target.value)}
                    placeholder="••••••••"
                    className={inputClass}
                  />
                </div>
                <div>
                  <label className="block text-xs font-medium text-slate-700 dark:text-slate-200 mb-1.5">
                    {t.account.confirmNewPassword}
                  </label>
                  <input
                    type="password"
                    required
                    minLength={6}
                    value={confirmNewPassword}
                    onChange={(e) => setConfirmNewPassword(e.target.value)}
                    placeholder="••••••••"
                    className={inputClass}
                  />
                </div>
              </div>

              {/* Password Strength Meter */}
              {newPassword.length > 0 && (
                <div className="space-y-1.5">
                  <div className="flex items-center justify-between text-[11px]">
                    <span className="text-slate-500 dark:text-slate-400">
                      {t.account.strengthLabel}
                    </span>
                    <span className="font-semibold text-slate-700 dark:text-slate-200">
                      {strengthMeta.label}
                    </span>
                  </div>
                  <div className="grid grid-cols-4 gap-1.5">
                    {[1, 2, 3, 4].map((lvl) => (
                      <div
                        key={lvl}
                        className={`h-1.5 rounded-full transition-colors ${
                          strength >= lvl
                            ? strengthMeta.color
                            : 'bg-slate-200/80 dark:bg-white/10'
                        }`}
                      />
                    ))}
                  </div>
                </div>
              )}

              <div className="pt-1 flex justify-end">
                <button
                  type="submit"
                  disabled={pwBusy}
                  className="px-5 py-2.5 rounded-xl text-xs font-semibold text-white bg-gradient-to-r from-blue-600 to-indigo-600 hover:from-blue-500 hover:to-indigo-500 shadow-md transition-all disabled:opacity-60 focus:outline-none"
                >
                  {pwBusy ? t.account.saving : t.account.updatePasswordBtn}
                </button>
              </div>
            </form>

            {/* 2FA Block */}
            <div className="lg:col-span-5 glass-card p-6 space-y-4">
              <div className="flex items-start justify-between gap-3">
                <div className="flex items-center gap-2.5">
                  <div className="h-9 w-9 rounded-xl bg-fuchsia-500/15 border border-fuchsia-400/30 text-fuchsia-600 dark:text-fuchsia-300 flex items-center justify-center shrink-0">
                    <ShieldCheck size={17} />
                  </div>
                  <div>
                    <h3 className="text-sm font-bold text-slate-900 dark:text-white">
                      {t.account.twoFaTitle}
                    </h3>
                  </div>
                </div>
                <span
                  className={`px-2.5 py-0.5 rounded-full text-[11px] font-semibold border shrink-0 ${
                    user.two_factor_enabled
                      ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border-emerald-400/30'
                      : 'bg-slate-500/15 text-slate-600 dark:text-slate-300 border-slate-400/25'
                  }`}
                >
                  {user.two_factor_enabled ? t.account.twoFaEnabled : t.account.twoFaDisabled}
                </span>
              </div>

              <p className="text-xs text-slate-500 dark:text-slate-400 leading-relaxed">
                {t.account.twoFaSubtitle}
              </p>

              {user.two_factor_enabled ? (
                <button
                  type="button"
                  disabled={twoFaBusy}
                  onClick={() => handleSetTwoFa(false)}
                  className="w-full py-2.5 px-4 rounded-xl text-xs font-semibold bg-rose-500/15 hover:bg-rose-500/25 text-rose-700 dark:text-rose-300 border border-rose-400/30 transition-all focus:outline-none"
                >
                  {t.account.twoFaDisableBtn}
                </button>
              ) : (
                <button
                  type="button"
                  onClick={() => setTwoFaModalOpen(true)}
                  className="w-full py-2.5 px-4 rounded-xl text-xs font-semibold text-white bg-gradient-to-r from-indigo-600 to-fuchsia-600 hover:from-indigo-500 hover:to-fuchsia-500 shadow-md transition-all focus:outline-none"
                >
                  {t.account.twoFaEnableBtn}
                </button>
              )}
            </div>
          </div>

          {/* Active Sessions Block */}
          <section className="glass-card p-6 space-y-4">
            <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
              <div>
                <h3 className="text-base font-bold text-slate-900 dark:text-white">
                  {t.account.sessionsTitle}
                </h3>
                <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5">
                  {t.account.sessionsSubtitle}
                </p>
              </div>

              <div className="flex flex-wrap items-center gap-2">
                {sessions.length > 1 && (
                  <button
                    type="button"
                    disabled={revokeBusy}
                    onClick={handleRevokeOthers}
                    className="glass-control px-3.5 py-2 rounded-xl text-xs font-semibold text-slate-800 dark:text-slate-100 focus:outline-none"
                  >
                    {t.account.revokeOthersBtn}
                  </button>
                )}
                <button
                  type="button"
                  onClick={onLogout}
                  className="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-xl text-xs font-semibold bg-rose-500/15 hover:bg-rose-500/25 border border-rose-400/30 text-rose-700 dark:text-rose-300 transition-all focus:outline-none"
                >
                  <LogOut size={13} />
                  <span>{t.account.logoutBtn}</span>
                </button>
              </div>
            </div>

            {sessionsNotice && (
              <div className="p-3 rounded-xl bg-emerald-500/15 border border-emerald-400/35 text-xs text-emerald-700 dark:text-emerald-300">
                {sessionsNotice}
              </div>
            )}

            <div className="space-y-2.5">
              {sessions.map((s) => (
                <div
                  key={s.id}
                  className="p-3.5 rounded-2xl bg-slate-100/70 dark:bg-white/[0.04] border border-slate-200/80 dark:border-white/[0.08] flex flex-wrap items-center justify-between gap-3 text-xs"
                >
                  <div className="flex items-center gap-3">
                    <div className="h-9 w-9 rounded-xl bg-blue-500/15 border border-blue-400/25 text-blue-600 dark:text-sky-400 flex items-center justify-center">
                      <Laptop size={16} />
                    </div>
                    <div>
                      <div className="font-semibold text-slate-900 dark:text-white flex items-center gap-2">
                        <span>{s.device_label}</span>
                        {s.is_current && (
                          <span className="px-2 py-0.5 rounded-full text-[10px] font-semibold bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border border-emerald-400/30">
                            {t.account.currentSessionBadge}
                          </span>
                        )}
                      </div>
                      <div className="text-[11px] text-slate-500 dark:text-slate-400 tabular-nums mt-0.5">
                        {t.account.lastActive}: {fmtTimestamp(s.last_seen_at)} · {s.ip_address}
                      </div>
                    </div>
                  </div>
                </div>
              ))}
            </div>
          </section>
        </div>
      )}

      {/* 2FA Setup Modal */}
      {twoFaModalOpen && (
        <div className="!mt-0 fixed inset-0 z-[100] flex items-center justify-center p-4 bg-slate-950/75 backdrop-blur-md">
          <div
            role="dialog"
            aria-modal="true"
            className="glass-card w-full max-w-md p-6 shadow-2xl space-y-5"
          >
            <div className="flex items-start justify-between gap-3">
              <div>
                <h3 className="text-base font-bold text-slate-900 dark:text-white">
                  {t.account.twoFaModalTitle}
                </h3>
                <p className="text-xs text-slate-500 dark:text-slate-400 mt-1">
                  {t.account.twoFaModalDesc}
                </p>
              </div>
              <button
                type="button"
                onClick={() => setTwoFaModalOpen(false)}
                className="p-1.5 rounded-lg text-slate-400 hover:text-slate-700 dark:hover:text-white focus:outline-none"
              >
                <X size={16} />
              </button>
            </div>

            {/* Clean Geometric Demo QR Code */}
            <div className="flex justify-center">
              <div className="p-3.5 rounded-2xl bg-white shadow-lg">
                <svg width="124" height="124" viewBox="0 0 21 21" className="text-slate-900">
                  <rect width="21" height="21" fill="#ffffff" />
                  <path
                    fill="currentColor"
                    d="M1 1h6v6H1zm1 1v4h4V2zm1 1h2v2H3zM14 1h6v6h-6zm1 1v4h4V2zm1 1h2v2h-2zM1 14h6v6H1zm1 1v4h4v-4zm1 1h2v2H3zM9 2h2v2H9zm0 4h1v2H9zm2 1h2v2h-2zM2 9h2v2H2zm4 0h3v1H6zm5 1h3v2h-3zm5-1h3v2h-3zM9 12h2v2H9zm4 1h2v3h-2zm4 1h2v2h-2zM9 16h3v3H9zm5 2h2v2h-2zm3 0h2v2h-2z"
                  />
                </svg>
              </div>
            </div>

            <div className="space-y-3 text-xs">
              <div>
                <div className="text-[11px] font-medium text-slate-500 dark:text-slate-400 mb-1">
                  {t.account.twoFaSecretLabel}
                </div>
                <div className="flex items-center justify-between gap-2 px-3 py-2 rounded-xl bg-slate-100/80 dark:bg-white/[0.05] border border-slate-200/80 dark:border-white/10 font-mono">
                  <span className="text-slate-900 dark:text-white truncate">{DEMO_SECRET_KEY}</span>
                  <button
                    type="button"
                    onClick={() => {
                      navigator.clipboard?.writeText(DEMO_SECRET_KEY);
                      setCopiedKey(true);
                      setTimeout(() => setCopiedKey(false), 1600);
                    }}
                    className="inline-flex items-center gap-1 text-blue-600 dark:text-sky-400 font-sans font-semibold shrink-0"
                  >
                    {copiedKey ? <Check size={12} /> : <Copy size={12} />}
                    <span>{copiedKey ? t.account.copied : t.account.copy}</span>
                  </button>
                </div>
              </div>

              <div>
                <div className="text-[11px] font-medium text-slate-500 dark:text-slate-400 mb-1.5">
                  {t.account.twoFaRecoveryLabel}
                </div>
                <div className="grid grid-cols-2 gap-2 font-mono">
                  {DEMO_RECOVERY_CODES.map((code) => (
                    <div
                      key={code}
                      className="px-3 py-1.5 rounded-lg bg-slate-100/75 dark:bg-white/[0.05] border border-slate-200/80 dark:border-white/10 text-center text-slate-800 dark:text-slate-200"
                    >
                      {code}
                    </div>
                  ))}
                </div>
              </div>
            </div>

            <div className="flex items-center justify-end gap-2.5 pt-1">
              <button
                type="button"
                onClick={() => setTwoFaModalOpen(false)}
                className="px-4 py-2 rounded-xl text-xs font-medium bg-slate-200/70 dark:bg-white/[0.08] text-slate-700 dark:text-slate-200"
              >
                {t.modals.cancel}
              </button>
              <button
                type="button"
                disabled={twoFaBusy}
                onClick={() => handleSetTwoFa(true)}
                className="px-4 py-2 rounded-xl text-xs font-semibold text-white bg-gradient-to-r from-blue-600 to-fuchsia-600 hover:from-blue-500 hover:to-fuchsia-500 shadow-md"
              >
                {t.account.twoFaConfirmBtn}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
};
