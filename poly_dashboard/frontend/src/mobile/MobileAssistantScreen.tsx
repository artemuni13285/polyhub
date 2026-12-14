import React, { useCallback, useEffect, useRef, useState } from 'react';
import { Bot, Send, Sparkles, Trash2 } from 'lucide-react';
import {
  clearAssistantHistory,
  fetchAssistantHistory,
  sendAssistantMessage,
  type AssistantMessage,
  type AssistantStatus,
} from '../api';
import { useI18n } from '../i18n';
import type { ContourEnv } from '../types';
import { getMobileStrings } from './mobileI18n';

const MAX_CHARS = 800;

interface MobileAssistantScreenProps {
  activeEnv: ContourEnv;
}

function renderInline(line: string, keyPrefix: string): React.ReactNode[] {
  const parts: React.ReactNode[] = [];
  const tokenRe = /(\*\*[^*]+\*\*|`[^`]+`)/g;
  let lastIdx = 0;
  let match: RegExpExecArray | null;
  let idx = 0;

  while ((match = tokenRe.exec(line)) !== null) {
    if (match.index > lastIdx) parts.push(line.slice(lastIdx, match.index));
    const raw = match[0];
    if (raw.startsWith('**') && raw.endsWith('**')) {
      parts.push(
        <strong key={`${keyPrefix}-b-${idx++}`} className="font-bold">
          {raw.slice(2, -2)}
        </strong>
      );
    } else if (raw.startsWith('`') && raw.endsWith('`')) {
      parts.push(
        <code
          key={`${keyPrefix}-c-${idx++}`}
          className="px-1.5 py-0.5 rounded text-[11.5px] font-mono m-tile"
        >
          {raw.slice(1, -1)}
        </code>
      );
    }
    lastIdx = match.index + raw.length;
  }
  if (lastIdx < line.length) parts.push(line.slice(lastIdx));
  return parts;
}

const FormattedText: React.FC<{ text: string }> = ({ text }) => {
  const lines = text.split('\n');
  const blocks: React.ReactNode[] = [];
  let listItems: string[] = [];

  const flush = (k: number) => {
    if (!listItems.length) return;
    blocks.push(
      <ul key={`ul-${k}`} className="space-y-1 pl-4 list-disc">
        {listItems.map((item, j) => (
          <li key={`li-${k}-${j}`} className="leading-relaxed">
            {renderInline(item, `li-${k}-${j}`)}
          </li>
        ))}
      </ul>
    );
    listItems = [];
  };

  lines.forEach((raw, i) => {
    const trimmed = raw.trim();
    if (!trimmed) {
      flush(i);
      return;
    }
    if (/^[-*•]\s+/.test(trimmed)) {
      listItems.push(trimmed.replace(/^[-*•]\s+/, ''));
      return;
    }
    flush(i);
    if (/^#{1,3}\s+/.test(trimmed)) {
      blocks.push(
        <div key={`h-${i}`} className="font-bold pt-1">
          {renderInline(trimmed.replace(/^#{1,3}\s+/, ''), `h-${i}`)}
        </div>
      );
      return;
    }
    blocks.push(
      <p key={`p-${i}`} className="leading-relaxed">
        {renderInline(trimmed, `p-${i}`)}
      </p>
    );
  });
  flush(lines.length);

  return <div className="space-y-1.5 break-words">{blocks}</div>;
};

export const MobileAssistantScreen: React.FC<MobileAssistantScreenProps> = ({ activeEnv }) => {
  const { lang } = useI18n();
  const ms = getMobileStrings(lang);

  const [messages, setMessages] = useState<AssistantMessage[]>([]);
  const [status, setStatus] = useState<AssistantStatus | null>(null);
  const [input, setInput] = useState('');
  const [loading, setLoading] = useState(true);
  const [sending, setSending] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  const scrollRef = useRef<HTMLDivElement>(null);

  const loadHistory = useCallback(async () => {
    setLoading(true);
    try {
      const res = await fetchAssistantHistory(activeEnv);
      setMessages(res.messages || []);
      setStatus(res.status || null);
      setErrorMsg(null);
    } catch {
      // ignore transient error
    } finally {
      setLoading(false);
    }
  }, [activeEnv]);

  useEffect(() => {
    loadHistory();
  }, [loadHistory]);

  useEffect(() => {
    if (scrollRef.current) {
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
    }
  }, [messages, sending]);

  const handleSend = async (overrideText?: string) => {
    const text = (overrideText ?? input).trim();
    if (!text || sending || text.length > MAX_CHARS) return;

    setErrorMsg(null);
    if (!overrideText) setInput('');
    setSending(true);

    const tempId = -Date.now();
    const optimistic: AssistantMessage = {
      id: tempId,
      role: 'user',
      content: text,
      created_at: new Date().toISOString(),
    };
    setMessages((prev) => [...prev, optimistic]);

    try {
      const res = await sendAssistantMessage(text, activeEnv);
      setStatus(res.status || null);
      setMessages(res.messages || []);
    } catch (err) {
      const code = err instanceof Error ? err.message : 'generic';
      setMessages((prev) => prev.filter((m) => m.id !== tempId));
      setErrorMsg(code === 'rate_limited' ? ms.assistant.rateLimited : ms.assistant.sendError);
    } finally {
      setSending(false);
    }
  };

  const handleClear = async () => {
    if (sending) return;
    try {
      const res = await clearAssistantHistory(activeEnv);
      setMessages(res.messages || []);
      setStatus(res.status || null);
      setErrorMsg(null);
    } catch {
      // ignore
    }
  };

  const isOnline = status ? status.configured : true;
  const quickPrompts = activeEnv === 'live' ? ms.assistant.quickLive : ms.assistant.quickPaper;

  return (
    <main data-testid="mobile-assistant-screen" className="m-main-chat">
      {/* Compact Chat Sub-Header */}
      <div
        className="px-4 py-2.5 flex items-center justify-between gap-2 border-b shrink-0"
        style={{ backgroundColor: 'var(--m-surface)', borderColor: 'var(--m-border)' }}
      >
        <div className="flex items-center gap-2.5 min-w-0">
          <div className="h-9 w-9 rounded-2xl bg-gradient-to-br from-blue-600 to-indigo-600 text-white flex items-center justify-center shrink-0">
            <Bot size={18} />
          </div>
          <div className="min-w-0">
            <div className="flex items-center gap-1.5">
              <span className="text-sm font-bold truncate">{ms.assistant.title}</span>
              <span
                className={`px-1.5 py-0.5 rounded-md text-[10px] font-bold uppercase shrink-0 ${
                  activeEnv === 'live' ? 'm-pill-amber' : 'm-pill-accent'
                }`}
              >
                {activeEnv === 'live' ? 'Live' : 'Paper'}
              </span>
            </div>
            <div className="flex items-center gap-1.5 text-[11px] m-text-muted truncate">
              <span
                className={`h-1.5 w-1.5 rounded-full shrink-0 ${
                  isOnline ? 'bg-emerald-500' : 'bg-amber-400'
                }`}
              />
              <span className="truncate">
                {activeEnv === 'live' ? ms.assistant.subtitleLive : ms.assistant.subtitlePaper}
              </span>
            </div>
          </div>
        </div>

        {messages.length > 0 && (
          <button
            type="button"
            onClick={handleClear}
            disabled={sending}
            className="p-2 rounded-xl m-tile m-text-muted shrink-0 disabled:opacity-40"
            aria-label={ms.assistant.clearHistory}
          >
            <Trash2 size={15} />
          </button>
        )}
      </div>

      {/* Scrollable Message List */}
      <div ref={scrollRef} className="flex-1 overflow-y-auto px-3.5 py-3.5 space-y-3">
        {!loading && messages.length === 0 && (
          <div className="space-y-3 pt-1">
            <div className="m-card-sm p-4 space-y-2 text-[13px] m-text-sec leading-relaxed">
              <div className="flex items-center gap-1.5 font-bold" style={{ color: 'var(--m-text)' }}>
                <Sparkles size={14} style={{ color: 'var(--m-accent)' }} />
                <span>Read-Only AI</span>
              </div>
              <p>{activeEnv === 'live' ? ms.assistant.welcomeLive : ms.assistant.welcomePaper}</p>
            </div>
          </div>
        )}

        {messages.map((msg) => {
          const isUser = msg.role === 'user';
          return (
            <div key={msg.id} className={`flex ${isUser ? 'justify-end' : 'justify-start'}`}>
              <div
                className={`max-w-[86%] px-3.5 py-2.5 text-[13.5px] ${
                  isUser
                    ? 'rounded-2xl rounded-tr-sm bg-blue-600 text-white'
                    : 'm-card-sm rounded-2xl rounded-tl-sm'
                }`}
              >
                {isUser ? (
                  <p className="whitespace-pre-wrap leading-relaxed break-words">{msg.content}</p>
                ) : (
                  <FormattedText text={msg.content} />
                )}
              </div>
            </div>
          );
        })}

        {sending && (
          <div className="flex justify-start">
            <div className="m-card-sm px-3.5 py-2.5 rounded-2xl rounded-tl-sm text-xs m-text-muted flex items-center gap-2">
              <span className="h-2 w-2 rounded-full bg-blue-500 animate-pulse" />
              <span>{ms.assistant.thinking}</span>
            </div>
          </div>
        )}

        {errorMsg && (
          <div className="p-3 rounded-2xl m-pill-neg text-xs font-medium">{errorMsg}</div>
        )}
      </div>

      {/* Quick Chips Strip + Sticky Composer (Keyboard-friendly) */}
      <div
        className="shrink-0 border-t px-3 pt-2 pb-2.5 space-y-2"
        style={{ backgroundColor: 'var(--m-surface)', borderColor: 'var(--m-border)' }}
      >
        <div className="flex items-center gap-1.5 overflow-x-auto m-no-scrollbar">
          {quickPrompts.map((prompt) => (
            <button
              key={prompt}
              type="button"
              disabled={sending}
              onClick={() => handleSend(prompt)}
              className="px-3 py-1.5 rounded-full text-xs font-medium m-tile whitespace-nowrap shrink-0 disabled:opacity-50"
            >
              {prompt}
            </button>
          ))}
        </div>

        <form
          onSubmit={(e) => {
            e.preventDefault();
            handleSend();
          }}
          className="flex items-end gap-2"
        >
          <textarea
            rows={1}
            value={input}
            maxLength={MAX_CHARS}
            onChange={(e) => setInput(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !e.shiftKey) {
                e.preventDefault();
                handleSend();
              }
            }}
            placeholder={ms.assistant.placeholder}
            className="m-input resize-none max-h-24 py-2.5 leading-snug"
          />
          <button
            type="submit"
            disabled={sending || !input.trim()}
            aria-label="Отправить"
            className="h-11 w-11 rounded-2xl bg-blue-600 text-white flex items-center justify-center shrink-0 disabled:opacity-45 active:scale-95 transition-transform"
          >
            <Send size={17} />
          </button>
        </form>
      </div>
    </main>
  );
};
