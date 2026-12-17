import React, { useCallback, useEffect, useRef, useState } from 'react';
import {
  ArrowRight,
  Bot,
  MessageCircle,
  Send,
  Sparkles,
  Trash2,
  X,
} from 'lucide-react';
import {
  clearAssistantHistory,
  fetchAssistantHistory,
  sendAssistantMessage,
  type AssistantMessage,
  type AssistantStatus,
} from '../api';
import type { BotData } from '../types';
import { fmtUsd } from '../utils/format';

const MAX_CHARS = 800;

function getQuickPrompts(env: 'paper' | 'live', hasWeather: boolean): readonly string[] {
  if (env === 'live') {
    return [
      'Итоги Live за 24ч',
      'Разбор открытых сделок Live',
      'Проверка лимитов и прокси',
      'Какие киты сейчас лучшие?',
    ];
  }
  return [
    'Итоги за 24ч',
    'Где сейчас убытки и почему?',
    hasWeather ? 'Аудит городов и китов' : 'Аудит китов и стратегий',
    'Что подкрутить до Micro-Live?',
  ];
}

function formatStrategiesCountRu(n: number): string {
  const mod100 = n % 100;
  const mod10 = n % 10;
  if (mod100 >= 11 && mod100 <= 14) return `${n} стратегий`;
  if (mod10 === 1) return `${n} стратегия`;
  if (mod10 >= 2 && mod10 <= 4) return `${n} стратегии`;
  return `${n} стратегий`;
}

function renderInlineMarkdown(line: string, keyPrefix: string): React.ReactNode[] {
  const parts: React.ReactNode[] = [];
  const tokenRe = /(\*\*[^*]+\*\*|`[^`]+`)/g;
  let lastIdx = 0;
  let match: RegExpExecArray | null;
  let idx = 0;

  while ((match = tokenRe.exec(line)) !== null) {
    if (match.index > lastIdx) {
      parts.push(line.slice(lastIdx, match.index));
    }
    const raw = match[0];
    if (raw.startsWith('**') && raw.endsWith('**')) {
      parts.push(
        <strong key={`${keyPrefix}-b-${idx++}`} className="font-semibold text-slate-900 dark:text-white">
          {raw.slice(2, -2)}
        </strong>
      );
    } else if (raw.startsWith('`') && raw.endsWith('`')) {
      parts.push(
        <code
          key={`${keyPrefix}-c-${idx++}`}
          className="px-1.5 py-0.5 rounded-md text-[11px] font-mono bg-slate-200/80 dark:bg-white/10 text-slate-800 dark:text-sky-200"
        >
          {raw.slice(1, -1)}
        </code>
      );
    }
    lastIdx = match.index + raw.length;
  }

  if (lastIdx < line.length) {
    parts.push(line.slice(lastIdx));
  }
  return parts;
}

const AssistantMessageBody: React.FC<{ text: string }> = ({ text }) => {
  const lines = text.split('\n');
  const blocks: React.ReactNode[] = [];
  let listItems: string[] = [];

  const flushList = (keyIdx: number) => {
    if (listItems.length === 0) return;
    blocks.push(
      <ul key={`ul-${keyIdx}`} className="space-y-1 pl-3.5 list-disc marker:text-sky-500/80">
        {listItems.map((item, j) => (
          <li key={`li-${keyIdx}-${j}`} className="leading-relaxed">
            {renderInlineMarkdown(item, `li-${keyIdx}-${j}`)}
          </li>
        ))}
      </ul>
    );
    listItems = [];
  };

  lines.forEach((rawLine, i) => {
    const trimmed = rawLine.trim();
    if (!trimmed) {
      flushList(i);
      return;
    }
    if (/^[-*•]\s+/.test(trimmed)) {
      listItems.push(trimmed.replace(/^[-*•]\s+/, ''));
      return;
    }
    flushList(i);
    if (/^#{1,3}\s+/.test(trimmed)) {
      const heading = trimmed.replace(/^#{1,3}\s+/, '');
      blocks.push(
        <div key={`h-${i}`} className="font-semibold text-slate-900 dark:text-white pt-1">
          {renderInlineMarkdown(heading, `h-${i}`)}
        </div>
      );
      return;
    }
    blocks.push(
      <p key={`p-${i}`} className="leading-relaxed">
        {renderInlineMarkdown(trimmed, `p-${i}`)}
      </p>
    );
  });
  flushList(lines.length);

  return <div className="space-y-1.5 break-words">{blocks}</div>;
};

export const AssistantWidget: React.FC<{
  env?: 'paper' | 'live';
  bots?: BotData[];
  initialBalanceUsd?: number;
}> = ({ env = 'paper', bots = [], initialBalanceUsd }) => {
  const [open, setOpen] = useState(false);
  const [messages, setMessages] = useState<AssistantMessage[]>([]);
  const [status, setStatus] = useState<AssistantStatus | null>(null);
  const [input, setInput] = useState('');
  const [loadingHistory, setLoadingHistory] = useState(false);
  const [sending, setSending] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  const scrollRef = useRef<HTMLDivElement>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);

  const loadHistory = useCallback(async () => {
    setLoadingHistory(true);
    try {
      const res = await fetchAssistantHistory(env);
      setMessages(res.messages || []);
      setStatus(res.status || null);
      setErrorMsg(null);
    } catch {
      // ignore transient error
    } finally {
      setLoadingHistory(false);
    }
  }, [env]);

  useEffect(() => {
    loadHistory();
  }, [loadHistory]);

  useEffect(() => {
    if (open) {
      loadHistory();
      setTimeout(() => textareaRef.current?.focus(), 120);
    }
  }, [open, loadHistory]);

  useEffect(() => {
    if (open && scrollRef.current) {
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
    }
  }, [messages, sending, open]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && open) setOpen(false);
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open]);

  const handleSend = async (overrideText?: string) => {
    const text = (overrideText ?? input).trim();
    if (!text || sending) return;
    if (text.length > MAX_CHARS) return;

    setErrorMsg(null);
    if (!overrideText) setInput('');
    setSending(true);

    // Optimistic user bubble
    const tempId = -Date.now();
    const optimistic: AssistantMessage = {
      id: tempId,
      role: 'user',
      content: text,
      created_at: new Date().toISOString(),
    };
    setMessages((prev) => [...prev, optimistic]);

    try {
      const res = await sendAssistantMessage(text, env);
      setStatus(res.status || null);
      setMessages(res.messages || []);
    } catch (err) {
      const code = err instanceof Error ? err.message : 'generic';
      setMessages((prev) => prev.filter((m) => m.id !== tempId));
      setErrorMsg(
        code === 'rate_limited'
          ? 'Слишком частые запросы к AI. Подождите минуту.'
          : 'Не удалось получить ответ ассистента. Попробуйте снова.'
      );
    } finally {
      setSending(false);
    }
  };

  const handleClear = async () => {
    if (sending) return;
    try {
      const res = await clearAssistantHistory(env);
      setMessages(res.messages || []);
      setStatus(res.status || null);
      setErrorMsg(null);
    } catch {
      setErrorMsg('Не удалось очистить историю.');
    }
  };

  const handleKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      handleSend();
    }
  };

  const isOnline = status ? status.configured : true;
  const hasWeather = bots.some(
    (b) => b.module_type === 'poly_weather' || b.id === 'poly_weather' || b.id === 'live_poly_weather'
  );
  const quickPrompts = getQuickPrompts(env, hasWeather);
  const stratCount = bots.length;
  const stratNamesList = bots.map((b) => b.name || b.id).filter(Boolean).join(', ');
  const depositLabel =
    typeof initialBalanceUsd === 'number' && initialBalanceUsd > 0
      ? ` (${fmtUsd(initialBalanceUsd, 0)})`
      : '';
  const statusSubtitle = !isOnline
    ? 'Ожидает vertex_sa.json'
    : env === 'live'
      ? `Онлайн • Vertex AI · Live-контур${stratCount > 0 ? ` (${formatStrategiesCountRu(stratCount)})` : ''}`
      : `Онлайн • Vertex AI · Paper${stratCount > 0 ? ` (${formatStrategiesCountRu(stratCount)})` : ''}`;
  const welcomeCopy =
    env === 'live'
      ? `Контекст изолирован под Live-контур${depositLabel}: вижу ${stratNamesList || 'активные Live-стратегии'}, белый список китов и статус прокси poly-riga.`
      : `Вижу живые цифры по активным Paper-стратегиям${depositLabel}${stratNamesList ? ` (${stratNamesList})` : ''}, рейтингу китов и фильтрам рынков. Задайте вопрос или выберите готовый разбор:`;

  return (
    <>
      {/* Floating Chat Window */}
      {open && (
        <section
          aria-label="Ассистент PolyHub"
          className="fixed bottom-[76px] left-3 right-3 sm:left-auto sm:right-5 sm:w-[380px] z-50 flex flex-col overflow-hidden rounded-3xl glass-dropdown border border-white/80 dark:border-white/15 shadow-[0_24px_64px_-12px_rgba(15,23,42,0.38)] dark:shadow-[0_28px_72px_-12px_rgba(0,0,0,0.82)]"
          style={{ maxHeight: 'min(580px, calc(100dvh - 100px))' }}
        >
          {/* Header */}
          <div className="px-4 py-3.5 flex items-center justify-between gap-2.5 border-b border-slate-200/75 dark:border-white/10 bg-white/55 dark:bg-white/[0.03] shrink-0">
            <div className="flex items-center gap-2.5 min-w-0">
              <div className="h-9 w-9 rounded-2xl bg-gradient-to-br from-sky-500 via-blue-600 to-indigo-600 text-white flex items-center justify-center shadow-[0_8px_20px_-4px_rgba(59,130,246,0.65)] shrink-0">
                <Bot size={18} />
              </div>
              <div className="min-w-0">
                <div className="text-sm font-bold text-slate-900 dark:text-white leading-tight truncate flex items-center gap-1.5">
                  <span>Ассистент PolyHub</span>
                  <span
                    className={`px-1.5 py-0.5 rounded-md text-[10px] font-bold uppercase tracking-wide ${
                      env === 'live'
                        ? 'bg-amber-500/20 text-amber-700 dark:text-amber-300 border border-amber-400/35'
                        : 'bg-sky-500/15 text-sky-700 dark:text-sky-300 border border-sky-400/30'
                    }`}
                  >
                    {env === 'live' ? 'Live' : 'Paper'}
                  </span>
                </div>
                <div className="flex items-center gap-1.5 text-[11px] text-slate-500 dark:text-slate-300/80 mt-0.5 truncate">
                  <span
                    className={`h-2 w-2 rounded-full shrink-0 ${
                      isOnline
                        ? 'bg-emerald-400 shadow-[0_0_8px_rgba(52,211,153,0.85)]'
                        : 'bg-amber-400'
                    }`}
                  />
                  <span className="truncate">
                    {statusSubtitle}
                  </span>
                </div>
              </div>
            </div>

            <div className="flex items-center gap-1 shrink-0">
              {messages.length > 0 && (
                <button
                  type="button"
                  onClick={handleClear}
                  disabled={sending}
                  title="Очистить историю"
                  aria-label="Очистить историю"
                  className="p-2 rounded-xl text-slate-500 dark:text-slate-400 hover:text-rose-600 dark:hover:text-rose-300 hover:bg-slate-200/60 dark:hover:bg-white/10 transition-colors focus:outline-none disabled:opacity-40"
                >
                  <Trash2 size={15} />
                </button>
              )}
              <button
                type="button"
                onClick={() => setOpen(false)}
                title="Закрыть"
                aria-label="Закрыть"
                className="p-2 rounded-xl text-slate-500 dark:text-slate-400 hover:text-slate-900 dark:hover:text-white hover:bg-slate-200/60 dark:hover:bg-white/10 transition-colors focus:outline-none"
              >
                <X size={16} />
              </button>
            </div>
          </div>

          {/* Messages Viewport */}
          <div
            ref={scrollRef}
            className="flex-1 overflow-y-auto px-4 py-4 space-y-3.5 min-h-[260px]"
          >
            {/* Welcome & Quick Prompt Chips */}
            {messages.length === 0 && !loadingHistory && (
              <div className="space-y-3.5">
                <div className="p-3.5 rounded-2xl rounded-tl-md bg-slate-100/85 dark:bg-white/[0.06] border border-slate-200/80 dark:border-white/10 text-xs text-slate-700 dark:text-slate-200 leading-relaxed space-y-1.5">
                  <div className="flex items-center gap-1.5 font-semibold text-slate-900 dark:text-white">
                    <Sparkles size={13} className="text-sky-500 dark:text-sky-400" />
                    <span>Read-Only аналитик портфеля</span>
                  </div>
                  <p>{welcomeCopy}</p>
                </div>

                <div className="space-y-2">
                  {quickPrompts.map((prompt) => (
                    <button
                      key={prompt}
                      type="button"
                      disabled={sending}
                      onClick={() => handleSend(prompt)}
                      className="glass-control w-full px-3.5 py-2.5 rounded-2xl text-left text-xs font-medium text-slate-800 dark:text-slate-100 flex items-center justify-between gap-2 group focus:outline-none disabled:opacity-50"
                    >
                      <span className="truncate">{prompt}</span>
                      <ArrowRight
                        size={13}
                        className="text-blue-500 dark:text-sky-400 shrink-0 transition-transform group-hover:translate-x-0.5"
                      />
                    </button>
                  ))}
                </div>
              </div>
            )}

            {/* Chat History */}
            {messages.map((msg) => {
              const isUser = msg.role === 'user';
              return (
                <div
                  key={msg.id}
                  className={`flex ${isUser ? 'justify-end' : 'justify-start'}`}
                >
                  <div
                    className={`max-w-[88%] px-3.5 py-2.5 text-xs ${
                      isUser
                        ? 'rounded-2xl rounded-tr-md bg-gradient-to-br from-blue-600 to-indigo-600 text-white shadow-[0_8px_20px_-6px_rgba(59,130,246,0.65)]'
                        : 'rounded-2xl rounded-tl-md bg-slate-100/90 dark:bg-white/[0.06] border border-slate-200/80 dark:border-white/10 text-slate-700 dark:text-slate-200'
                    }`}
                  >
                    {isUser ? (
                      <p className="whitespace-pre-wrap break-words leading-relaxed">{msg.content}</p>
                    ) : (
                      <AssistantMessageBody text={msg.content} />
                    )}
                  </div>
                </div>
              );
            })}

            {/* Generating indicator */}
            {sending && (
              <div className="flex justify-start">
                <div className="px-3.5 py-2.5 rounded-2xl rounded-tl-md bg-slate-100/90 dark:bg-white/[0.06] border border-slate-200/80 dark:border-white/10 text-xs text-slate-500 dark:text-slate-300 flex items-center gap-2">
                  <span className="flex items-center gap-1">
                    <span className="h-1.5 w-1.5 rounded-full bg-sky-500 animate-bounce [animation-delay:-0.2s]" />
                    <span className="h-1.5 w-1.5 rounded-full bg-blue-500 animate-bounce [animation-delay:-0.1s]" />
                    <span className="h-1.5 w-1.5 rounded-full bg-indigo-500 animate-bounce" />
                  </span>
                  <span>Анализирую портфель…</span>
                </div>
              </div>
            )}

            {errorMsg && (
              <div className="p-2.5 rounded-xl bg-rose-500/15 border border-rose-400/30 text-[11px] text-rose-700 dark:text-rose-200">
                {errorMsg}
              </div>
            )}
          </div>

          {/* Input Footer */}
          <div className="p-3 border-t border-slate-200/75 dark:border-white/10 bg-white/55 dark:bg-white/[0.03] shrink-0 space-y-1.5">
            <div className="flex items-end gap-2">
              <textarea
                ref={textareaRef}
                rows={1}
                maxLength={MAX_CHARS}
                value={input}
                onChange={(e) => setInput(e.target.value)}
                onKeyDown={handleKeyDown}
                disabled={sending}
                placeholder="Задайте вопрос по портфелю..."
                className="glass-input flex-1 resize-none max-h-24 px-3.5 py-2.5 rounded-2xl text-xs text-slate-900 dark:text-white placeholder:text-slate-400 dark:placeholder:text-slate-500 leading-snug"
              />
              <button
                type="button"
                disabled={sending || !input.trim()}
                onClick={() => handleSend()}
                aria-label="Отправить"
                className="h-10 w-10 rounded-2xl bg-gradient-to-br from-blue-600 to-indigo-600 hover:from-blue-500 hover:to-indigo-500 text-white flex items-center justify-center shadow-[0_8px_20px_-4px_rgba(59,130,246,0.65)] transition-all disabled:opacity-45 shrink-0 focus:outline-none"
              >
                <Send size={15} />
              </button>
            </div>
            <div className="flex items-center justify-between px-1 text-[10.5px] text-slate-400 dark:text-slate-500 tabular-nums">
              <span>Read-Only · без изменения сделок и лимитов</span>
              <span>
                {input.length} / {MAX_CHARS}
              </span>
            </div>
          </div>
        </section>
      )}

      {/* Floating Bottom-Right Trigger Button */}
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-label={open ? 'Закрыть Ассистента' : 'Открыть Ассистента PolyHub'}
        aria-expanded={open}
        className={`fixed bottom-4 right-4 sm:bottom-5 sm:right-5 z-50 flex items-center justify-center transition-all duration-200 focus:outline-none ${
          open
            ? 'h-12 w-12 rounded-full bg-slate-900 dark:bg-white text-white dark:text-slate-900 shadow-[0_14px_32px_-6px_rgba(15,23,42,0.55)] hover:scale-105'
            : 'h-12 pl-4 pr-5 rounded-full bg-gradient-to-r from-blue-600 via-indigo-600 to-violet-600 hover:from-blue-500 hover:to-violet-500 text-white shadow-[0_14px_34px_-6px_rgba(79,70,229,0.7)] hover:scale-[1.03] gap-2.5'
        }`}
      >
        {open ? (
          <X size={20} />
        ) : (
          <>
            <span className="relative flex items-center justify-center">
              <MessageCircle size={18} />
              <span
                className={`absolute -top-0.5 -right-0.5 h-2.5 w-2.5 rounded-full ring-2 ring-indigo-600 ${
                  isOnline ? 'bg-emerald-400' : 'bg-amber-400'
                }`}
              />
            </span>
            <span className="text-xs sm:text-[13px] font-semibold tracking-tight">Ассистент</span>
          </>
        )}
      </button>
    </>
  );
};
