import { useEffect, useRef, useState } from "react";
import {
  AlertTriangle,
  Bot,
  Brain,
  FileText,
  Image as ImageIcon,
  Loader2,
  Maximize2,
  Mic,
  Paperclip,
  PenLine,
  Save,
  Send,
  Square,
  Terminal,
  X,
} from "lucide-react";
import clsx from "clsx";
import { api, extractErrorMessage } from "../lib/api";
import { formatBytes } from "../lib/format";
import { useLocalSettings, useAppStore } from "../store/useAppStore";
import Modal from "./Modal";
import type { PendingAttachment } from "../types";

interface ComposerProps {
  onOpenSettings?: () => void;
}

const THINKING_BADGE_LABEL: Record<string, string> = {
  LOW: "Low",
  MEDIUM: "Medium",
  HIGH: "High",
  EXTRA_HIGH: "XHigh",
};

const PYTHON_BADGE_LABEL: Record<string, string> = {
  auto: "Авто",
  always: "Всегда",
  off: "Выкл",
};

// Чипы мягкого прерывания (steering, Шаг 9): клик по одному из них сохраняет
// частичный результат (think + Python-шаги), дописывает компактную инструкцию
// коррекции и сразу возобновляет генерацию с учётом накопленного прогресса.
// Этап 2: forceAnswer — чипс «Хватит думать…» гасит размышления на следующий запуск.
const STEER_CHIPS: Array<{ label: string; text: string; hint: string; forceAnswer?: boolean }> = [
  {
    label: "⚡ Хватит думать, отвечай",
    text: "Хватит думать — отвечай сразу.",
    hint: "Мягко прервать поток: частичный think и Python-шаги сохраняются, генерация сразу продолжается прямым ответом (размышления выключаются)",
    forceAnswer: true,
  },
  {
    label: "🐍 Проверь через Python",
    text: "Проверь ответ через Python: прогони ключевые вычисления в песочнице.",
    hint: "Прервать генерацию и добавить инструкцию проверить результат кодом",
  },
  {
    label: "✂️ Короче, без воды",
    text: "Короче, без воды: перепиши ответ компактно.",
    hint: "Прервать генерацию и добавить инструкцию ответить кратко, без вступлений и пересказов",
  },
];

export default function Composer({ onOpenSettings }: ComposerProps) {
  const draftText = useAppStore((state) => state.draftText);
  const setDraftText = useAppStore((state) => state.setDraftText);
  const sendMessage = useAppStore((state) => state.sendMessage);
  const stopGeneration = useAppStore((state) => state.stopGeneration);
  const steerGeneration = useAppStore((state) => state.steerGeneration);
  const sendThinkingThread = useAppStore((state) => state.sendThinkingThread);
  const pauseForThread = useAppStore((state) => state.pauseForThread);
  const generating = useAppStore((state) => state.generating);
  const activeId = useAppStore((state) => state.activeId);
  const tokenStats = useAppStore((state) => state.tokenStats);
  const uploadQueue = useAppStore((state) => state.uploadQueue);
  const clearUploadQueue = useAppStore((state) => state.clearUploadQueue);
  const settings = useLocalSettings();
  const pythonMode = useAppStore((state) => state.pythonMode);
  // CLI-агент (Харнес): переключатель виден только локальному ПК / доверенному
  // устройству; для файловой работы чату нужна привязанная рабочая папка.
  const authStatus = useAppStore((state) => state.authStatus);
  const harnessEnabled = useAppStore((state) => state.harnessEnabled);
  const setHarnessEnabled = useAppStore((state) => state.setHarnessEnabled);
  const harnessPreset = useAppStore((state) => state.harnessPreset);
  const workspace = useAppStore((state) => state.workspace);
  const harnessAllowed = Boolean(authStatus && (authStatus.isLocal || authStatus.isTrusted));
  const harnessNeedsFolder = harnessAllowed && harnessEnabled && !workspace?.exists;

  const [attachments, setAttachments] = useState<PendingAttachment[]>([]);
  const [uploading, setUploading] = useState(0);
  const [uploadError, setUploadError] = useState<string | null>(null);
  const [isDragging, setIsDragging] = useState(false);
  const [expanded, setExpanded] = useState(false);
  // Шаг 6.4: одноразовый глобальный RAG-поиск по памяти других чатов.
  const [recallMemory, setRecallMemory] = useState(false);
  // Защита от повторного steering, пока первый запрос /steer ещё в полёте.
  const [steering, setSteering] = useState(false);
  // Этап 2: режим «Обсудить в мыслях» — Enter отправляет вопрос в мини-обсуждение
  // (блиц-ответ в блоке мыслей), а не инструкцией мягкого прерывания.
  const [threadMode, setThreadMode] = useState(false);
  // Голосовой ввод (VoiceInput): idle → starting (запуск / загрузка модели
  // Whisper в VRAM) → waiting (непрерывное ожидание диктовки по Right Alt;
  // буфер обмена опрашивается каждые 400 мс, каждая новая фраза дописывается
  // в черновик). Режим гаснет только по повторному клику на микрофон, кнопке
  // отмены ✕ или отправке сообщения. Счётчик сессии гасит устаревшие опросы.
  const [voiceState, setVoiceState] = useState<"idle" | "starting" | "waiting">("idle");
  const [voiceError, setVoiceError] = useState<string | null>(null);
  const dragCounter = useRef(0);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const imageInputRef = useRef<HTMLInputElement>(null);
  const voiceSessionRef = useRef(0);
  const voiceStartTimerRef = useRef<number | null>(null);
  const voicePollTimerRef = useRef<number | null>(null);
  const voiceBaselineRef = useRef("");
  const draftTextRef = useRef(draftText);

  useEffect(() => {
    setAttachments([]);
    setUploadError(null);
    setUploading(0);
    setRecallMemory(false);
    setThreadMode(false);
  }, [activeId]);

  // Свежее значение черновика для колбэка опроса буфера: диктовка может
  // прийти, когда пользователь параллельно печатает или редактирует поле.
  useEffect(() => {
    draftTextRef.current = draftText;
  }, [draftText]);

  // Размонтирование: гасим таймеры запуска/опроса и устаревающие сессии.
  useEffect(
    () => () => {
      voiceSessionRef.current += 1;
      if (voiceStartTimerRef.current !== null) {
        window.clearTimeout(voiceStartTimerRef.current);
      }
      if (voicePollTimerRef.current !== null) {
        window.clearTimeout(voicePollTimerRef.current);
      }
    },
    [],
  );

  useEffect(() => {
    const node = textareaRef.current;
    if (!node) return;
    node.style.height = "auto";
    node.style.height = `${Math.min(220, Math.max(48, node.scrollHeight))}px`;
  }, [draftText]);

  const addFiles = async (files: FileList | File[]) => {
    const list = Array.from(files);
    if (!list.length) return;
    const session = activeId;
    setUploadError(null);
    for (const file of list) {
      if (file.size > 50 * 1024 * 1024) {
        setUploadError(`«${file.name}» больше 50 МБ`);
        continue;
      }
      setUploading((value) => value + 1);
      try {
        const uploaded = await api.uploadAsset(file);
        if (!uploaded) continue;
        const kind: "image" | "file" = uploaded.mimeType.startsWith("image/") ? "image" : "file";
        if (useAppStore.getState().activeId !== session) continue;
        setAttachments((current) => [
          ...current,
          {
            upload: uploaded,
            kind,
            slot: kind === "image" ? "inlineImage" : "inlineFile",
          },
        ]);
      } catch (error) {
        // extractErrorMessage разворачивает и FastAPI 422-массивы, и объекты
        // detail — пользователь всегда видит читаемый текст, а не [object Object].
        setUploadError(`«${file.name}»: ${extractErrorMessage(error)}`);
      } finally {
        setUploading((value) => Math.max(0, value - 1));
      }
    }
  };

  useEffect(() => {
    if (!uploadQueue.length) return;
    const files = uploadQueue;
    clearUploadQueue();
    void addFiles(files);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [uploadQueue]);

  // Страховочные слушатели на window (capture-фаза): гарантированно гасят
  // подсказку о перетаскивании, даже если браузер не прислал dragleave или
  // файл отпущен вне поля ввода / перетаскивание прервано (Esc, dragend).
  useEffect(() => {
    const resetDragState = () => {
      dragCounter.current = 0;
      setIsDragging(false);
    };
    const onWindowDrop = () => resetDragState();
    const onWindowDragEnd = () => resetDragState();
    const onWindowDragLeave = (event: DragEvent) => {
      if (!event.relatedTarget) resetDragState();
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") resetDragState();
    };
    window.addEventListener("drop", onWindowDrop, true);
    window.addEventListener("dragend", onWindowDragEnd, true);
    window.addEventListener("dragleave", onWindowDragLeave, true);
    window.addEventListener("keydown", onKeyDown, true);
    return () => {
      window.removeEventListener("drop", onWindowDrop, true);
      window.removeEventListener("dragend", onWindowDragEnd, true);
      window.removeEventListener("dragleave", onWindowDragLeave, true);
      window.removeEventListener("keydown", onKeyDown, true);
    };
  }, []);

  const submit = (generate: boolean) => {
    const text = draftText;
    const files = attachments;
    if ((!text.trim() && !files.length) || generating) return;
    // Отправка сообщения выключает непрерывный режим голосового ввода
    // (Enter / кнопка «Отправить» / «Без ответа» / Ctrl+Enter в редакторе).
    stopVoice();
    // Одноразовый режим: флаг уходит только на это сообщение и сразу гаснет,
    // чтобы память не тянулась в следующие отправки.
    const useGlobalMemory = recallMemory;
    setRecallMemory(false);
    setAttachments([]);
    setUploadError(null);
    setDraftText("");
    setExpanded(false);
    void sendMessage(text, files, { generate, useGlobalMemory });
    requestAnimationFrame(() => textareaRef.current?.focus());
  };

  const canSend = Boolean(draftText.trim() || attachments.length) && !generating;

  // Мягкое прерывание генерации: инструкция уходит бэкенду, частичный результат
  // сохраняется, затем генерация автоматически продолжается с коррекцией.
  const steer = async (text: string, forceAnswer = false) => {
    const instruction = text.trim();
    if (!instruction || steering || !generating) return;
    // Коррекция во время генерации — тоже отправка: гасим режим диктовки.
    stopVoice();
    setSteering(true);
    try {
      await steerGeneration(instruction, forceAnswer);
    } finally {
      setSteering(false);
    }
  };

  // Этап 2: вопрос в мини-обсуждение мыслей (блиц-ответ, основная генерация на паузе).
  const askThread = async () => {
    const question = draftText.trim();
    if (!question) return;
    // Вопрос в мини-обсуждение — тоже отправка: гасим режим диктовки.
    stopVoice();
    setDraftText("");
    await sendThinkingThread(question);
  };

  // ─── Голосовой ввод (VoiceInput) ──────────────────────────────────────────
  // Бэкенд запускает системную утилиту VoiceInput (свёрнутое окно) и читает
  // буфер обмена Windows. VoiceInput вставляет диктовку через буфер
  // (pyperclip.copy + Ctrl+V), поэтому опрос буфера ловит текст даже при
  // неактивной вкладке LAS: диктовать можно из любого окна/программы.

  const clearVoiceTimers = () => {
    if (voiceStartTimerRef.current !== null) {
      window.clearTimeout(voiceStartTimerRef.current);
      voiceStartTimerRef.current = null;
    }
    if (voicePollTimerRef.current !== null) {
      window.clearTimeout(voicePollTimerRef.current);
      voicePollTimerRef.current = null;
    }
  };

  // Выход из режима диктовки: счётчик сессии + отмена таймеров гасят и
  // запущенный опрос буфера, и уже улетающий запрос /voice/ensure.
  const stopVoice = () => {
    voiceSessionRef.current += 1;
    clearVoiceTimers();
    setVoiceState("idle");
  };

  // Режим ожидания диктовки (непрерывный): запоминаем текущий буфер обмена
  // и опрашиваем его каждые 400 мс. Любой новый текст = диктовка; аккуратно
  // дописываем его в конец черновика через пробел и обновляем снимок буфера
  // на последнюю диктовку, чтобы не задвоить фразу. Опрос продолжается до
  // повторного клика по микрофону, отмены ✕ или отправки сообщения.
  const beginVoiceWaiting = async (session: number) => {
    let baseline = "";
    try {
      const clip = await api.voiceClipboard();
      baseline = clip.text ?? "";
    } catch {
      // Буфер не прочитан — базой считаем пустоту: любая диктовка пройдёт.
    }
    if (voiceSessionRef.current !== session) return;
    voiceBaselineRef.current = baseline;
    setVoiceState("waiting");
    const poll = async () => {
      if (voiceSessionRef.current !== session) return;
      try {
        const clip = await api.voiceClipboard();
        const dictated = (clip.text ?? "").trim();
        if (dictated && dictated !== voiceBaselineRef.current.trim()) {
          // Диктовка пришла. Если вкладка была в фокусе, Ctrl+V уже вставил
          // текст нативно — не дублируем его в черновик.
          const draft = draftTextRef.current;
          if (!draft.endsWith(dictated)) {
            setDraftText(draft.trim() ? `${draft.trimEnd()} ${dictated}` : dictated);
          }
          // Режим непрерывный: новый снимок буфера = последняя диктовка,
          // опрос не прерываем и ждём следующую фразу.
          voiceBaselineRef.current = clip.text ?? "";
        }
      } catch {
        // Временный сбой чтения буфера (503) — просто продолжаем опрос.
      }
      if (voiceSessionRef.current === session) {
        voicePollTimerRef.current = window.setTimeout(() => void poll(), 400);
      }
    };
    voicePollTimerRef.current = window.setTimeout(() => void poll(), 400);
  };

  const startVoice = async () => {
    setVoiceError(null);
    const session = ++voiceSessionRef.current;
    setVoiceState("starting");
    try {
      const ensure = await api.voiceEnsure();
      if (voiceSessionRef.current !== session) return;
      if (!ensure.justStarted) {
        // VoiceInput уже работал — сразу переходим к ожиданию диктовки.
        await beginVoiceWaiting(session);
        return;
      }
      // Процесс только что подняли: даём ~2.5 с на загрузку модели Whisper
      // в VRAM, затем переходим к ожиданию диктовки.
      voiceStartTimerRef.current = window.setTimeout(() => {
        voiceStartTimerRef.current = null;
        if (voiceSessionRef.current === session) void beginVoiceWaiting(session);
      }, 2500);
    } catch (error) {
      if (voiceSessionRef.current === session) {
        clearVoiceTimers();
        setVoiceState("idle");
        setVoiceError(extractErrorMessage(error));
      }
    }
  };

  return (
    <div className="relative flex-none px-3 pb-[calc(0.75rem+env(safe-area-inset-bottom))] pt-1.5 sm:px-5 sm:pb-4">
      <div className="mx-auto w-full max-w-4xl">
        {!settings.model ? (
          <button
            type="button"
            className="mb-2 flex w-full items-center gap-2 rounded-lg border border-amber-300/20 bg-amber-300/[0.06] px-3 py-2 text-left text-[11px] text-amber-200 transition-colors hover:bg-amber-300/[0.1]"
            onClick={onOpenSettings}
          >
            <AlertTriangle size={13} className="flex-none" />
            Модель не выбрана. Укажите локальный API и модель в правой панели.
            <span className="ml-auto text-amber-300/80">Настройки →</span>
          </button>
        ) : null}

        <div
          className={clsx(
            "relative rounded-2xl border bg-[#0a1120]/95 shadow-[0_18px_60px_rgba(0,0,0,.4)] transition-all duration-150",
            isDragging
              ? "border-accent-400/70 ring-2 ring-accent-500/20"
              : "border-white/[0.11] focus-within:border-accent-400/50 focus-within:ring-2 focus-within:ring-accent-500/10",
          )}
          onDragEnter={(event) => {
            if (!event.dataTransfer?.types?.includes("Files")) return;
            dragCounter.current += 1;
            setIsDragging(true);
          }}
          onDragOver={(event) => {
            event.preventDefault();
          }}
          onDragLeave={() => {
            dragCounter.current = Math.max(0, dragCounter.current - 1);
            if (dragCounter.current === 0) setIsDragging(false);
          }}
          onDrop={(event) => {
            event.preventDefault();
            dragCounter.current = 0;
            setIsDragging(false);
            if (event.dataTransfer.files?.length) void addFiles(event.dataTransfer.files);
          }}
        >
          {attachments.length || uploading ? (
            <div className="flex flex-wrap gap-1.5 border-b border-white/[0.06] px-2.5 pb-2 pt-2.5">
              {attachments.map((attachment) => (
                <div
                  key={attachment.upload.tempId}
                  className="group flex max-w-[240px] items-center gap-2 rounded-lg border border-white/10 bg-white/[0.035] p-1 pr-1.5"
                >
                  {attachment.kind === "image" ? (
                    <img
                      src={attachment.upload.previewUrl}
                      alt={attachment.upload.name}
                      className="h-8 w-8 flex-none rounded object-cover"
                    />
                  ) : attachment.upload.thumbUrl ? (
                    <img
                      src={attachment.upload.thumbUrl}
                      alt={attachment.upload.name}
                      className="h-8 w-8 flex-none rounded border border-white/15 bg-white object-cover object-top"
                    />
                  ) : (
                    <div className="flex h-8 w-8 flex-none items-center justify-center rounded bg-black/25">
                      <FileText size={15} className="text-amber-300" />
                    </div>
                  )}
                  <div className="min-w-0">
                    <div className="truncate text-[10.5px] text-ink-200" title={attachment.upload.name}>
                      {attachment.upload.name}
                    </div>
                    <div className="text-[9px] text-ink-500">
                      {formatBytes(attachment.upload.size)}
                    </div>
                  </div>
                  <button
                    type="button"
                    className="icon-btn h-6 w-6 flex-none opacity-60 hover:!text-rose-300 group-hover:opacity-100"
                    onClick={() =>
                      setAttachments((current) =>
                        current.filter(
                          (item) => item.upload.tempId !== attachment.upload.tempId,
                        ),
                      )
                    }
                    title="Убрать вложение"
                  >
                    <X size={12} />
                  </button>
                </div>
              ))}
              {uploading > 0 ? (
                <div className="flex items-center gap-2 rounded-lg border border-white/10 bg-white/[0.025] px-2.5 py-2 text-[10px] text-ink-300">
                  <Loader2 size={13} className="spin" />
                  Загружаю {uploading}…
                </div>
              ) : null}
            </div>
          ) : null}

          {generating ? (
            <div className="flex flex-wrap items-center gap-1.5 border-b border-white/[0.06] px-2.5 pb-2 pt-2.5">
              <span className="mr-0.5 self-center text-[9.5px] text-ink-500">
                Мягкая коррекция — прогресс сохранится:
              </span>
              {STEER_CHIPS.map((chip) => (
                <button
                  key={chip.label}
                  type="button"
                  className="chip py-0.5 text-[10px]"
                  disabled={steering}
                  title={chip.hint}
                  onClick={() => void steer(chip.text, Boolean(chip.forceAnswer))}
                >
                  {chip.label}
                </button>
              ))}
              <button
                type="button"
                className={clsx(
                  "chip py-0.5 text-[10px] transition-colors",
                  threadMode &&
                    "!border-sky-300/40 !bg-sky-400/[0.12] text-sky-200",
                )}
                onClick={() => {
                  const next = !threadMode;
                  setThreadMode(next);
                  // Фикс гонки: при включении режима во время генерации сразу
                  // ставим стрим на паузу — накопленные мысли/контент
                  // сохраняются в чанк модели, карточка ответа остаётся,
                  // и есть время дочитать мысль и напечатать вопрос.
                  if (next && generating) void pauseForThread();
                }}
                title={
                  threadMode
                    ? "Режим «Обсудить в мыслях» включён: Enter отправит вопрос в мини-обсуждение (блиц-ответ), основная генерация встанет на паузу. Нажмите, чтобы выключить"
                    : "Обсудить в мыслях: вопрос уйдёт в мини-трейл внутри блока мыслей (блиц-ответ 1–2 предложения), не засоряя ленту чата. Во время генерации поток сразу встанет на паузу, а накопленные мысли сохранятся"
                }
              >
                💬 Обсудить в мыслях
              </button>
            </div>
          ) : null}

          <div className="relative">
            <textarea
              ref={textareaRef}
              className="block max-h-[220px] min-h-[48px] w-full resize-none overflow-y-auto bg-transparent px-3.5 pb-1 pr-11 pt-3 text-[13.5px] leading-relaxed text-ink-100 outline-none placeholder:text-ink-500"
              placeholder={
                generating
                  ? threadMode
                    ? "Вопрос в мыслях… Enter — спросить в мини-обсуждении (блиц-ответ)"
                    : "Модель отвечает… Enter — мягко остановить и скорректировать (нужен текст)"
                  : "Спросите модель…  Enter — отправить, Shift+Enter — новая строка"
              }
              value={draftText}
              onChange={(event) => setDraftText(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "Enter" && !event.shiftKey) {
                  event.preventDefault();
                  if (generating) {
                    // Этап 2: режим «Обсудить в мыслях» — вопрос в мини-трейл мыслей.
                    if (threadMode) {
                      void askThread();
                      return;
                    }
                    // Мягкое прерывание: текст в поле = инструкция коррекции.
                    if (draftText.trim()) void steer(draftText);
                    return;
                  }
                  if (canSend) submit(true);
                }
              }}
              onPaste={(event) => {
                const files = event.clipboardData?.files;
                if (files?.length) {
                  event.preventDefault();
                  void addFiles(files);
                }
              }}
              rows={1}
            />
            <button
              type="button"
              className="icon-btn absolute right-2 top-2.5 z-10 h-6 w-6"
              onClick={() => setExpanded(true)}
              title="Развернуть редактор промпта"
            >
              <Maximize2 size={12} />
            </button>
          </div>

          {voiceState !== "idle" ? (
            <div
              className={clsx(
                "flex items-center gap-1.5 px-3.5 pb-1 text-[10.5px]",
                voiceState === "waiting" ? "text-rose-200" : "text-sky-200",
              )}
            >
              {voiceState === "starting" ? (
                <>
                  <Loader2 size={11} className="spin flex-none" />
                  Запуск VoiceInput…
                </>
              ) : (
                <>
                  <Mic size={11} className="flex-none animate-pulse" />
                  Диктуйте по горячей клавише (Right Alt)…
                </>
              )}
              <button
                type="button"
                className="icon-btn ml-auto h-5 w-5"
                onClick={stopVoice}
                title="Выключить режим голосового ввода"
              >
                <X size={11} />
              </button>
            </div>
          ) : null}

          {voiceError ? (
            <div className="flex items-center gap-1.5 px-3.5 pb-1 text-[10.5px] text-rose-300">
              <AlertTriangle size={11} />
              {voiceError}
            </div>
          ) : null}

          {uploadError ? (
            <div className="flex items-center gap-1.5 px-3.5 pb-1 text-[10.5px] text-rose-300">
              <AlertTriangle size={11} />
              {uploadError}
            </div>
          ) : null}

          {harnessNeedsFolder ? (
            <div className="flex items-center gap-1.5 px-3.5 pb-1 text-[10px] text-amber-200/90">
              <AlertTriangle size={11} className="flex-none" />
              CLI-агенту нужна рабочая папка: привяжите её в правой панели
              («Рабочая папка ПК»), иначе агент не запустится.
            </div>
          ) : null}

          <div className="flex flex-wrap items-center gap-1 px-2 py-1.5">
            <input
              ref={fileInputRef}
              type="file"
              multiple
              className="hidden"
              onChange={(event) => {
                if (event.target.files) void addFiles(event.target.files);
                event.target.value = "";
              }}
            />
            <input
              ref={imageInputRef}
              type="file"
              accept="image/*"
              multiple
              className="hidden"
              onChange={(event) => {
                if (event.target.files) void addFiles(event.target.files);
                event.target.value = "";
              }}
            />
            <button
              type="button"
              className="icon-btn"
              onClick={() => fileInputRef.current?.click()}
              title="Прикрепить файл"
              disabled={generating}
            >
              <Paperclip size={16} />
            </button>
            <button
              type="button"
              className="icon-btn"
              onClick={() => imageInputRef.current?.click()}
              title="Прикрепить изображение"
              disabled={generating}
            >
              <ImageIcon size={16} />
            </button>
            <button
              type="button"
              className={clsx(
                "icon-btn",
                voiceState === "waiting" && "!text-rose-300",
                voiceState === "starting" && "!text-sky-300",
              )}
              onClick={() => (voiceState === "idle" ? void startVoice() : stopVoice())}
              title={
                voiceState === "idle"
                  ? "Голосовой ввод: запустит VoiceInput и непрерывно будет ждать диктовку по горячей клавише (Right Alt) — каждая фраза дописывается в поле; повторный клик выключит режим"
                  : "Выключить режим голосового ввода (диктовка по Right Alt)"
              }
            >
              <Mic
                size={16}
                className={clsx(voiceState !== "idle" && "animate-pulse")}
              />
            </button>

            <button
              type="button"
              className={clsx(
                "ml-1 inline-flex h-8 flex-none items-center gap-1.5 rounded-lg border px-2 text-[10.5px] font-medium transition-colors",
                recallMemory
                  ? "border-violet-300/40 bg-violet-400/[0.14] text-violet-200 shadow-[0_0_0_1px_rgba(167,139,250,.14)_inset]"
                  : "border-white/[0.09] bg-white/[0.03] text-ink-400 hover:border-white/15 hover:text-ink-100",
              )}
              onClick={() => setRecallMemory((value) => !value)}
              disabled={generating}
              title={
                recallMemory
                  ? "Глобальный поиск по памяти других чатов (RAG) включён: выдержки попадут только в это сообщение, затем кнопка выключится"
                  : "Вспомнить релевантное из памяти других чатов (RAG) — одноразово, только для следующего сообщения"
              }
            >
              <Brain
                size={14}
                className={clsx("flex-none", recallMemory && "text-violet-300 animate-pulse")}
              />
              <span className="hidden sm:inline">Вспомнить из чатов</span>
              <span className="sm:hidden">Память</span>
            </button>

            {harnessAllowed ? (
              <button
                type="button"
                className={clsx(
                  "ml-1 inline-flex h-8 flex-none items-center gap-1.5 rounded-lg border px-2 text-[10.5px] font-medium transition-colors",
                  harnessEnabled
                    ? "border-sky-300/40 bg-sky-400/[0.14] text-sky-200 shadow-[0_0_0_1px_rgba(56,189,248,.14)_inset]"
                    : "border-white/[0.09] bg-white/[0.03] text-ink-400 hover:border-white/15 hover:text-ink-100",
                )}
                onClick={() => setHarnessEnabled(!harnessEnabled)}
                disabled={generating}
                title={
                  harnessEnabled
                    ? "CLI-агент включён: модель может делегировать файловую работу внешнему агенту в рабочей папке чата. Нажмите, чтобы выключить"
                    : "Включить CLI-агента: объёмная работа с файлами/кодом делегируется внешнему агенту (пресет настраивается в правой панели)"
                }
              >
                <Bot
                  size={14}
                  className={clsx("flex-none", harnessEnabled && "text-sky-300")}
                />
                <span>
                  Агент · {harnessPreset ?? "…"}: {harnessEnabled ? "Авто" : "Выкл"}
                </span>
              </button>
            ) : null}

            <div className="ml-1 hidden items-center gap-1.5 text-[9.5px] text-ink-500 sm:flex">
              {settings.thinkingLevel !== "NONE" ? (
                <span className="badge border-violet-300/20 bg-violet-300/[0.06] text-violet-200">
                  <Brain size={10} />
                  Мышление · {THINKING_BADGE_LABEL[settings.thinkingLevel] ?? settings.thinkingLevel} · 65536
                </span>
              ) : null}
              <span
                className={clsx(
                  "badge",
                  pythonMode === "off"
                    ? "border-white/10 bg-white/[0.04] text-ink-500"
                    : "border-emerald-300/20 bg-emerald-300/[0.06] text-emerald-200",
                )}
                title="Режим выполнения Python-кода в песочнице (настраивается в правой панели)"
              >
                <Terminal size={10} />
                Python · {PYTHON_BADGE_LABEL[pythonMode] ?? pythonMode}
              </span>
              {tokenStats ? (
                <span title="Приблизительный размер текущего контекста">
                  {tokenStats.total.toLocaleString("ru-RU")} ток.
                </span>
              ) : null}
              {settings.model ? (
                <span className="max-w-[160px] truncate font-mono" title={settings.model}>
                  {settings.model}
                </span>
              ) : null}
            </div>

            <div className="ml-auto flex items-center gap-1.5">
              {generating ? (
                <button type="button" className="btn btn-danger" onClick={stopGeneration}>
                  <Square size={12} fill="currentColor" />
                  Остановить
                </button>
              ) : (
                <>
                  <button
                    type="button"
                    className="btn btn-ghost hidden sm:inline-flex"
                    onClick={() => submit(false)}
                    disabled={!canSend}
                    title="Добавить сообщение в JSON без генерации ответа"
                  >
                    <Save size={13} />
                    Без ответа
                  </button>
                  <button
                    type="button"
                    className="btn btn-primary h-9 px-3.5"
                    onClick={() => submit(true)}
                    disabled={!canSend}
                    title="Отправить и сгенерировать ответ"
                  >
                    <Send size={14} />
                    Отправить
                  </button>
                </>
              )}
            </div>
          </div>

          {isDragging ? (
            <div className="pointer-events-none absolute inset-0 flex items-center justify-center rounded-2xl border-2 border-dashed border-accent-400/60 bg-[#0a1120]/85 text-[12px] text-accent-200 backdrop-blur-sm">
              Отпустите файлы, чтобы прикрепить
            </div>
          ) : null}
        </div>

        <div className="mt-1.5 flex items-center gap-2 px-1 text-[9.5px] text-ink-600">
          <span>Вложения хранятся локально и встраиваются в JSON чата.</span>
          <span className="ml-auto hidden sm:inline">
            Enter — отправить · Shift+Enter — перенос · Ctrl+V — вставить изображение
          </span>
        </div>
      </div>

      <Modal
        open={expanded}
        onClose={() => setExpanded(false)}
        icon={<PenLine size={16} />}
        title="Промпт"
        subtitle="Удобное редактирование длинного текста · полностью синхронизирован с полем ввода"
        size="full"
        bodyClassName="p-4"
        footer={
          <>
            <span className="mr-auto font-mono text-[11px] text-ink-400">
              {draftText.length.toLocaleString("ru-RU")} символов
              <span className="text-ink-600"> · Ctrl+Enter — отправить</span>
            </span>
            <button type="button" className="btn" onClick={() => setExpanded(false)}>
              <X size={13} />
              Готово
            </button>
            <button
              type="button"
              className="btn btn-primary"
              onClick={() => submit(true)}
              disabled={!canSend}
            >
              <Send size={13} />
              Отправить
            </button>
          </>
        }
      >
        <textarea
          autoFocus
          className="field h-[calc(75vh-170px)] min-h-[300px] w-full resize-none text-[14px] leading-relaxed"
          placeholder="Длинный промпт для модели…"
          value={draftText}
          onChange={(event) => setDraftText(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
              event.preventDefault();
              if (canSend) submit(true);
            }
          }}
          onPaste={(event) => {
            const files = event.clipboardData?.files;
            if (files?.length) {
              event.preventDefault();
              void addFiles(files);
            }
          }}
          spellCheck={false}
        />
      </Modal>
    </div>
  );
}
