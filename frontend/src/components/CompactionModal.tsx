import { useEffect, useMemo, useState } from "react";
import { Archive, BookOpenText, Loader2, Save, ScrollText, Sparkles } from "lucide-react";
import { useAppStore } from "../store/useAppStore";
import { formatNumber } from "../lib/format";
import ConfirmDialog from "./ConfirmDialog";
import Modal from "./Modal";

interface CompactionModalProps {
  open: boolean;
  onClose: () => void;
}

/**
 * «Договорённости и выжимка» (Шаг 6.1Б): просмотр и ручное редактирование
 * памяти чата — краткого пересказа, несгораемых договорённостей и стиля/ГОСТов.
 * Записывается в data/compaction/<id>.json (PUT /api/chats/{id}/compaction),
 * оригинальный файл GAS не трогается.
 */
export default function CompactionModal({ open, onClose }: CompactionModalProps) {
  const compaction = useAppStore((s) => s.compaction);
  const compactionLoading = useAppStore((s) => s.compactionLoading);
  const compactNow = useAppStore((s) => s.compactNow);
  const saveCompaction = useAppStore((s) => s.saveCompaction);
  const resetCompaction = useAppStore((s) => s.resetCompaction);

  const [summary, setSummary] = useState("");
  const [agreementsText, setAgreementsText] = useState("");
  const [styleAndRules, setStyleAndRules] = useState("");
  const [saving, setSaving] = useState(false);
  const [confirmResetOpen, setConfirmResetOpen] = useState(false);

  // синхронизируем форму с записью при открытии и после внешних изменений
  const recordKey = compaction
    ? `${compaction.updatedAt ?? ""}|${compaction.exists ? 1 : 0}|${compaction.compactedUntilIndex}`
    : "";
  useEffect(() => {
    if (!open) return;
    setSummary(compaction?.summary ?? "");
    setAgreementsText((compaction?.agreements ?? []).join("\n"));
    setStyleAndRules(compaction?.styleAndRules ?? "");
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, recordKey]);

  const agreements = useMemo(
    () =>
      agreementsText
        .split("\n")
        .map((line) => line.trim())
        .filter(Boolean),
    [agreementsText],
  );

  // Сравниваем исходный текст textarea с исходными пунктами договора:
  // любое реальное изменение (в том числе пробелы и пустые строки) активирует «Сохранить».
  const agreementsTextRaw = (compaction?.agreements ?? []).join("\n");
  const dirty =
    summary !== (compaction?.summary ?? "") ||
    styleAndRules !== (compaction?.styleAndRules ?? "") ||
    agreementsText !== agreementsTextRaw;

  const hasRecord = Boolean(compaction?.exists);

  const onSave = async () => {
    setSaving(true);
    try {
      const ok = await saveCompaction({ summary, agreements, styleAndRules });
      if (ok) onClose();
    } finally {
      setSaving(false);
    }
  };

  return (
    <>
      <Modal
        open={open}
        onClose={onClose}
        size="lg"
        icon={<BookOpenText size={17} className="text-sky-300" />}
        title="Договорённости и выжимка"
        subtitle={
          hasRecord
            ? `Память чата: середина диалога сжата до сообщения ${compaction?.compactedUntilIndex}, ` +
              `${formatNumber(compaction?.originalTokens ?? 0)} → ${formatNumber(compaction?.compactedTokens ?? 0)} ток. ` +
              `Закреплённых сообщений: ${compaction?.pinnedIndices.length ?? 0}. Всё это уходит в запрос вместо архива.`
            : "Сжатия ещё нет. Нажмите «Сжать сейчас» — модель перескажет середину диалога, а здесь можно будет " +
              "всё поправить вручную: пересказ, несгораемые договорённости и стиль/ГОСТы."
        }
        footer={
          <>
            <button
              type="button"
              className="btn btn-ghost mr-auto text-[11px]"
              onClick={() => setConfirmResetOpen(true)}
              disabled={!hasRecord || compactionLoading || saving}
              title="Удалить запись сжатия — в запрос снова пойдёт полный активный хвост"
            >
              <Archive size={13} />
              Сбросить сжатие
            </button>
            <button
              type="button"
              className="btn text-[11px]"
              onClick={() => void compactNow()}
              disabled={compactionLoading || saving}
              title="Пересобрать выжимку: модель заново перескажет середину диалога"
            >
              {compactionLoading ? <Loader2 size={13} className="spin" /> : <Sparkles size={13} />}
              {compactionLoading ? "Сжимаю…" : "Сжать сейчас"}
            </button>
            <button
              type="button"
              className="btn btn-primary text-[11px]"
              onClick={() => void onSave()}
              disabled={!dirty || saving || compactionLoading}
            >
              {saving ? <Loader2 size={13} className="spin" /> : <Save size={13} />}
              {saving ? "Сохраняю…" : "Сохранить"}
            </button>
          </>
        }
      >
        <div className="flex flex-col gap-4">
          <label className="block">
            <span className="mb-1 flex items-center gap-1.5 text-[10.5px] font-semibold uppercase tracking-wider text-ink-300">
              <ScrollText size={12} />
              Краткий пересказ (session_summary)
            </span>
            <textarea
              className="field min-h-[140px] resize-y text-[12.5px] leading-relaxed"
              value={summary}
              onChange={(e) => setSummary(e.target.value)}
              placeholder="Что уже обсуждалось: темы, решения, найденные факты…"
              spellCheck={false}
            />
          </label>

          <label className="block">
            <span className="mb-1 flex items-center gap-1.5 text-[10.5px] font-semibold uppercase tracking-wider text-ink-300">
              <BookOpenText size={12} />
              Несгораемые договорённости (одна на строку)
            </span>
            <textarea
              className="field min-h-[110px] resize-y font-mono text-[12px] leading-relaxed"
              value={agreementsText}
              onChange={(e) => setAgreementsText(e.target.value)}
              placeholder={
                "Пользователь просит отвечать по-русски\nФормат ответа: ГОСТ 7.32\nНе выдумывать источники…"
              }
              spellCheck={false}
            />
            <span className="mt-1 block text-[10px] text-ink-400">
              Ровно {agreements.length} {plural(agreements.length, "договорённость", "договорённости", "договорённостей")} —
              пустые строки игнорируются, текст передаётся модели дословно.
            </span>
          </label>

          <label className="block">
            <span className="mb-1 flex items-center gap-1.5 text-[10.5px] font-semibold uppercase tracking-wider text-ink-300">
              <ScrollText size={12} />
              Стиль и ГОСТы
            </span>
            <textarea
              className="field min-h-[110px] resize-y text-[12.5px] leading-relaxed"
              value={styleAndRules}
              onChange={(e) => setStyleAndRules(e.target.value)}
              placeholder="Требования к стилю текста, оформления и ГОСТам, выработанные в диалоге…"
              spellCheck={false}
            />
          </label>

          {compaction?.pinnedIndices.length ? (
            <div className="rounded-lg border border-white/[0.07] bg-white/[0.02] px-3 py-2 text-[11px] text-ink-300">
              Закреплённые сообщения (индексы чанков):{" "}
              <span className="font-mono text-ink-200">{compaction.pinnedIndices.join(", ")}</span>{" "}
              — они не попадают под сжатие и всегда уходят в запрос целиком.
            </div>
          ) : null}
        </div>
      </Modal>

      <ConfirmDialog
        open={confirmResetOpen}
        title="Сбросить сжатие?"
        description={
          "Запись памяти чата будет удалена: пересказ, договорённости и закреплённые сообщения. " +
          "Сам чат не изменится — в запрос снова пойдёт полный активный хвост переписки."
        }
        confirmLabel="Сбросить"
        onConfirm={() => resetCompaction()}
        onClose={() => setConfirmResetOpen(false)}
      />
    </>
  );
}

function plural(n: number, one: string, few: string, many: string): string {
  const mod10 = n % 10;
  const mod100 = n % 100;
  if (mod10 === 1 && mod100 !== 11) return one;
  if (mod10 >= 2 && mod10 <= 4 && (mod100 < 10 || mod100 >= 20)) return few;
  return many;
}
