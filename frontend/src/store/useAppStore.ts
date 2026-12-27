import { create } from "zustand";
import { useShallow } from "zustand/react/shallow";
import { api, ApiError, extractErrorMessage, getAccessPin, getDeviceId, streamGenerate } from "../lib/api";
import {
  findLastUserIndex,
  isThought,
  tokenInputs,
  truncationCutoff,
} from "../lib/frames";
import { estimateTokens } from "../lib/frames";
import { formatBytes } from "../lib/format";
import { formatTimecode, youtubeWatchUrl } from "../lib/youtube";
import type {
  AppSettings,
  AttachmentSlot,
  AuthStatus,
  ChatDocument,
  ChatSummary,
  Chunk,
  CompactionRecord,
  GenerateDoneEvent,
  GenerateEvent,
  GasChat,
  HarnessRun,
  LocalApiSettings,
  ModelInfo,
  PendingAttachment,
  PythonMode,
  PythonRun,
  SearchProgress,
  StreamingState,
  ThinkingLevel,
  TokenStats,
  TraceStep,
  UrlContextItem,
  WorkspaceInfo,
  YoutubeTranscriptMode,
  YoutubeVideo,
} from "../types";

const LAST_CHAT_KEY = "local-ai-studio:last-chat";
// Шаг 7.2: режим Python-песочницы — локальное предпочтение UI (по умолчанию «auto»).
const PYTHON_MODE_KEY = "local-ai-studio:python-mode";
// CLI-агент (Харнес): флаг «Авто/Выкл» из Composer — локальное предпочтение UI
// (по умолчанию включён; работает только на локальном ПК/доверенном устройстве).
const HARNESS_ENABLED_KEY = "local-ai-studio:harness-enabled";

function readPythonMode(): PythonMode {
  const value = localStorage.getItem(PYTHON_MODE_KEY);
  return value === "always" || value === "off" ? value : "auto";
}

function readHarnessEnabled(): boolean {
  return localStorage.getItem(HARNESS_ENABLED_KEY) !== "off";
}

type SaveState = "idle" | "saving" | "saved" | "error";

// YouTube-кэш на видео (этап 4): «uncached» = 404 от GET /api/youtube/{id}
// (видео не разобрано), «cached» = есть meta/транскрипт в data/youtube_cache/.
export interface YoutubeVideoEntry {
  status: "loading" | "cached" | "uncached";
  video: YoutubeVideo | null;
}

/** Один ход Q&A панели «Вклиниться в агента» (вопрос + строки ответа агента). */
export interface SteerTurn {
  question: string;
  lines: string[];
  done: boolean;
  error?: string;
}

interface AppState {
  chats: ChatSummary[];
  folder: string;
  chatDir: string;
  activeId: string | null;
  doc: ChatDocument | null;
  settings: AppSettings;
  /** Глобальные настройки загружены с бэкенда (bootstrap): до этого момента
   *  settings — дефолты, и авто-синхронизации (выбор модели по каталогу)
   *  молчать: иначе каждый F5 давал бы ложный тост «модель переключена». */
  settingsLoaded: boolean;
  loadingChats: boolean;
  loadingDoc: boolean;
  error: string | null;
  notice: string | null;
  saveState: SaveState;
  dirty: boolean;
  models: ModelInfo[];
  modelsLoading: boolean;
  modelsError: string | null;
  modelsBaseUrl: string;
  tokenStats: TokenStats | null;
  tokenLoading: boolean;
  urlContextItems: UrlContextItem[];
  youtube: Record<string, YoutubeVideoEntry>;
  streaming: StreamingState | null;
  generating: boolean;
  draftText: string;
  uploadQueue: File[];
  isHistoryOpen: boolean;

  // ── Python-песочница (Шаг 7.2) ──
  pythonMode: PythonMode;
  setPythonMode: (mode: PythonMode) => void;

  // ── CLI-агент (Харнес) ──
  /** Эфемерный флаг «Авто/Выкл» (localStorage, по образцу pythonMode). */
  harnessEnabled: boolean;
  setHarnessEnabled: (enabled: boolean) => void;
  /** История Q&A панели «Вклиниться в агента» по chatId: ходы НЕ перезаписывают,
   *  а накапливаются в скроллящейся ленте; живёт в store, чтобы переживать
   *  перемонтирование карточки (стриминг → сохранённое сообщение). */
  steerHistory: Record<string, SteerTurn[]>;
  /** Добавляет пустой ход с вопросом, возвращает его индекс в истории чата. */
  appendSteerTurn: (chatId: string, question: string) => number;
  /** Точечный патч хода (строки ответа / done / error) по индексу. */
  patchSteerTurn: (
    chatId: string,
    index: number,
    patch: (turn: SteerTurn) => SteerTurn,
  ) => void;
  /** Состояние PIN-доступа (GET /api/auth/status): isLocal/isTrusted для UI. */
  authStatus: AuthStatus | null;
  /** Пресет CLI-агента из /api/settings/harness (null — гость/не загружено). */
  harnessPreset: string | null;

  // ── Рабочая папка ПК для Python (Шаг 8.1) ──
  workspace: WorkspaceInfo | null;
  workspaceLoading: boolean;
  refreshWorkspace: () => Promise<void>;
  pickWorkspace: () => Promise<void>;
  detachWorkspace: () => Promise<void>;
  restoreWorkspaceBackup: () => Promise<void>;

  bootstrap: () => Promise<void>;
  loadChats: (refresh?: boolean) => Promise<void>;
  selectChatDir: () => Promise<void>;
  queueFiles: (files: FileList | File[]) => void;
  clearUploadQueue: () => void;
  openChat: (id: string) => Promise<void>;
  createChat: (title: string, autoTitle?: boolean) => Promise<void>;
  renameActive: (title: string) => Promise<void>;
  deleteChat: (id: string) => Promise<void>;
  setError: (message: string | null) => void;
  setNotice: (message: string | null) => void;
  setHistoryOpen: (open: boolean) => void;
  setDraftText: (text: string) => void;
  refreshTokens: () => Promise<void>;
  compaction: CompactionRecord | null;
  compactionLoading: boolean;
  refreshCompaction: () => Promise<void>;
  compactNow: () => Promise<boolean>;
  saveCompaction: (payload: {
    summary: string;
    agreements: string[];
    styleAndRules: string;
  }) => Promise<boolean>;
  resetCompaction: () => Promise<void>;
  togglePin: (index: number) => Promise<void>;
  refreshUrlContext: () => Promise<void>;
  setUrlExcluded: (urlId: string, excluded: boolean) => Promise<void>;
  probeYoutube: (videoId: string) => Promise<void>;
  refreshYoutube: (videoId: string) => Promise<void>;
  parseYoutube: (
    videoId: string,
    mode?: YoutubeTranscriptMode,
    forceRefresh?: boolean,
    startSec?: number | null,
    endSec?: number | null,
  ) => Promise<boolean>;
  extractYoutubeFrames: (
    videoId: string,
    startSec?: number | null,
    endSec?: number | null,
  ) => Promise<boolean>;
  captureYoutubeFrame: (videoId: string, timestampSec: number) => Promise<boolean>;
  uploadYoutubeFrame: (videoId: string, file: File, timestampSec: number) => Promise<boolean>;
  deleteYoutubeFrame: (videoId: string, frameId: string) => Promise<boolean>;
  saveNow: () => Promise<boolean>;
  scheduleSave: (delay?: number) => void;
  updateChat: (mutator: (chat: GasChat) => void, options?: { save?: boolean }) => void;
  updateChunkText: (index: number, text: string) => void;
  deleteFrames: (indices: number[]) => void;
  deleteAttachment: (index: number, slot: AttachmentSlot) => void;
  bindAttachment: (
    index: number,
    slot: AttachmentSlot,
    localName: string,
    details?: { size?: number; mimeType?: string },
  ) => void;
  setSystemInstruction: (text: string) => void;
  updateLocalApi: (partial: Partial<LocalApiSettings>) => void;
  updateGlobalSettings: (
    partial: Partial<AppSettings> & {
      clearApiKey?: boolean;
      clearBraveApiKey?: boolean;
      clearTavilyApiKey?: boolean;
    },
  ) => Promise<void>;
  saveApiKey: (key: string) => Promise<boolean>;
  clearApiKey: () => Promise<void>;
  loadModels: (force?: boolean, autoSelectFirst?: boolean) => Promise<void>;
  sendMessage: (
    text: string,
    attachments: PendingAttachment[],
    options?: { generate?: boolean; useGlobalMemory?: boolean },
  ) => Promise<void>;
  regenerateFrom: (startIndex: number, options?: { useGlobalMemory?: boolean }) => Promise<void>;
  stopGeneration: () => void;
  /** Мягкое прерывание генерации (steering): сохранить частичный результат, добавить инструкцию и продолжить. */
  steerGeneration: (text: string, forceAnswer?: boolean) => Promise<void>;
  /** Этап 2: мини-обсуждение в мыслях (Thinking Thread) — блиц-вопрос без продолжения основной генерации. */
  sendThinkingThread: (text: string) => Promise<void>;
  /** Фикс гонки: мягкая пауза стрима при включении режима «Обсудить в мыслях» —
   *  накопленные мысли/контент сохраняются в чанк модели, карточка ответа остаётся. */
  pauseForThread: () => Promise<void>;
  /** Этап 2: «▶ Продолжить основную задачу» после мини-обсуждения. */
  resumeThinkingThread: () => Promise<void>;
  /** Харнес: «▷ Продолжить в чате» — продолжить ответ основной модели LAS с
   *  учётом отчёта CLI-агента (user-чанк с отчётом + регенерация от него). */
  continueAfterAgentReport: (reportText: string) => Promise<void>;
  refreshActive: () => Promise<void>;

  // ── Режим «Инкогнито» (Шаг 4) ──
  /** true = активен временный чат: история живёт только в React state (нет
   *  записи в БД/на диск, память/RAG отключена), исчезает при F5/закрытии. */
  incognitoActive: boolean;
  /** Начать инкогнито: эфемерный документ в state, LAST_CHAT_KEY стёрт. */
  startIncognito: () => void;
  /** Завершить инкогнито: временный чат уничтожается (без автосохранения). */
  stopIncognito: () => void;
  toggleIncognito: () => void;
  /** «💾 Сохранить в чаты»: запись эфемерного чата в основную БД одним запросом. */
  saveTemporaryChat: () => Promise<boolean>;
}

let saveTimer: ReturnType<typeof setTimeout> | null = null;
let tokenTimer: ReturnType<typeof setTimeout> | null = null;
let savedTimer: ReturnType<typeof setTimeout> | null = null;
let savePromise: Promise<boolean> | null = null;
let saveQueued = false;
let tokenRequestSeq = 0;
let activeAbort: AbortController | null = null;
let tokenAbort: AbortController | null = null;
// Счётчик потоков генерации: steerGeneration инкрементит его, чтобы отменить
// коллбэки старого SSE-потока (данные/finally больше не применяются к store).
let streamSeq = 0;

// ── Инкогнито (Шаг 4) ──
// Одноразовые steering-флаги (forceAnswer и пр.) из ответа POST /steer:
// следующий generate() эфемерного чата уносит их в теле запроса — чат-мет на
// диске для инкогнито не существует.
let pendingSteerMeta: Record<string, unknown> | null = null;
// Partial-буфер стрима, приостановленного ради «Обсудить в мыслях»: к моменту
// отправки вопроса стрим мог уже умереть (бэкенд снимает active из
// _ACTIVE_STREAMS в finally), а thinking_thread всё ещё должен получить
// накопленные мысли/контент как partialThinking/partialContent.
let pendingThreadPartial: { reasoning: string; content: string } | null = null;

/** Эфемерный id инкогнито-чата: base64url("Incognito <ts>") — проходит
 *  бэкендовые chat_id_decode + SAFE_CHAT_ID_RE (кириллица — нет), при этом
 *  файла чата на диске не существует (эфемерность = отсутствие файла). */
function ephemeralChatId(): string {
  return btoa(`Incognito ${Date.now()}`)
    .replace(/\+/g, "-")
    .replace(/\//g, "_")
    .replace(/=+$/, "");
}

const defaultSettings: AppSettings = {
  baseUrl: "http://localhost:1234/v1",
  model: "",
  reasoningMode: false,
  thinkingLevel: "HIGH",
  temperature: 1.0,
  maxOutputTokens: 8192,
  topP: 0.95,
  sendAttachments: true,
  contextWindow: 131072,
  urlContext: true,
  searchEnabled: false,
  searchMode: "auto",
  searchProvider: "searxng_crawl",
  searxngUrl: "",
  // «Вайб-шопинг»: дефолты совпадают с бэкендом (config.py :: DEFAULT_SETTINGS).
  vibeShoppingMode: "auto",
  shopScope: "all",
  shopCity: "Тольятти",
  hasApiKey: false,
  responseVerbosity: "concise",
  cleanRussian: true,
  diagnosticMode: false,
};

const THINKING_LEVEL_VALUES: ThinkingLevel[] = ["NONE", "LOW", "MEDIUM", "HIGH", "EXTRA_HIGH"];

// Отображение нашего уровня в GAS-поле runSettings.thinkingLevel (обратная совместимость).
const GAS_THINKING_BY_LEVEL: Record<ThinkingLevel, string> = {
  NONE: "THINKING_NONE",
  LOW: "THINKING_LOW",
  MEDIUM: "THINKING_HIGH",
  HIGH: "THINKING_HIGH",
  EXTRA_HIGH: "THINKING_HIGH",
};

// Чтение уровней из старых GAS-чатов.
const GAS_LEVEL_ALIASES: Record<string, ThinkingLevel> = {
  THINKING_NONE: "NONE",
  THINKING_MINIMAL: "LOW",
  THINKING_LOW: "LOW",
  THINKING_HIGH: "HIGH",
};

// thinkingLevels модели из /api/llm/models ("off"|"low"|"medium"|"high"|"xhigh")
// → наш канон ThinkingLevel (бэкенд: llm.THINKING_LEVEL_BY_API_NAME).
const THINKING_LEVEL_FROM_API: Record<string, ThinkingLevel> = {
  off: "NONE",
  low: "LOW",
  medium: "MEDIUM",
  high: "HIGH",
  xhigh: "EXTRA_HIGH",
};

// При смене модели, если текущий thinkingLevel отсутствует в thinkingLevels
// новой модели, автоматически переключается на "HIGH" (для модели без поддержки
// reasoning — пустой массив — на "NONE"). Модель не найдена в списке (введён
// ID вручную) — уровень не трогаем; бэкенд при генерации маппит безопасно сам.
function thinkingLevelForModel(
  modelId: string,
  models: ModelInfo[],
  current: ThinkingLevel,
): ThinkingLevel | null {
  const model = models.find((item) => item.id === modelId);
  if (!model || !Array.isArray(model.thinkingLevels)) return null;
  const allowed = model.thinkingLevels
    .map((name) => THINKING_LEVEL_FROM_API[String(name).toLowerCase()])
    .filter((level): level is ThinkingLevel => Boolean(level));
  if (allowed.includes(current)) return null;
  return allowed.length ? "HIGH" : "NONE";
}

function isThinkingLevel(value: unknown): value is ThinkingLevel {
  return THINKING_LEVEL_VALUES.includes(value as ThinkingLevel);
}

// Цепочка совместимости: localApi.thinkingLevel → legacy localApi.reasoningMode →
// GAS runSettings.thinkingLevel → глобальная настройка → HIGH.
function resolveThinkingLevel(
  doc: ChatDocument | null,
  settings: AppSettings,
): ThinkingLevel {
  const local = doc?.chat.runSettings?.localApi;
  if (isThinkingLevel(local?.thinkingLevel)) return local.thinkingLevel;
  if (typeof local?.reasoningMode === "boolean") {
    return local.reasoningMode ? "HIGH" : "NONE";
  }
  const gas = doc?.chat.runSettings?.thinkingLevel;
  if (gas && GAS_LEVEL_ALIASES[String(gas)]) return GAS_LEVEL_ALIASES[String(gas)];
  if (isThinkingLevel(settings.thinkingLevel)) return settings.thinkingLevel;
  return "HIGH";
}

function cloneChat(chat: GasChat): GasChat {
  return structuredClone(chat);
}

function upsertSummary(chats: ChatSummary[], summary: ChatSummary): ChatSummary[] {
  const next = chats.filter((chat) => chat.id !== summary.id);
  next.unshift(summary);
  return next;
}

function errorMessage(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  // Любой другой объект/строку тоже разворачиваем в читаемый текст
  // (в том числе FastAPI-овский detail в виде объекта или массива 422).
  return extractErrorMessage(error);
}

/** Транскрипт тяжёлый (полный текст + сегменты) — в store держим только сводку. */
function stripYoutubeVideo(video: YoutubeVideo): YoutubeVideo {
  if (!video.transcript) return { ...video, transcript: null };
  const { text, segments, ...summary } = video.transcript;
  return {
    ...video,
    transcript: {
      ...summary,
      segmentsCount: summary.segmentsCount ?? segments?.length ?? 0,
      textLength: summary.textLength ?? text?.length ?? 0,
    },
  };
}

function localSettingsFor(doc: ChatDocument | null, settings: AppSettings): LocalApiSettings {
  const local = doc?.chat.runSettings?.localApi;
  const thinkingLevel = resolveThinkingLevel(doc, settings);
  const reasoning = thinkingLevel !== "NONE";
  return {
    baseUrl: local?.baseUrl || settings.baseUrl,
    model: local?.model || settings.model || "",
    reasoningMode: reasoning,
    thinkingLevel,
    temperature: local?.temperature ?? settings.temperature,
    maxOutputTokens: reasoning ? 65536 : local?.maxOutputTokens ?? settings.maxOutputTokens,
    topP: local?.topP ?? settings.topP,
    sendAttachments: local?.sendAttachments ?? settings.sendAttachments,
    contextWindow: local?.contextWindow ?? settings.contextWindow,
    urlContext: local?.urlContext ?? settings.urlContext ?? true,
    searchEnabled:
      typeof local?.searchEnabled === "boolean"
        ? local.searchEnabled
        : settings.searchEnabled ?? false,
    searchMode: local?.searchMode ?? settings.searchMode ?? "auto",
    responseVerbosity: local?.responseVerbosity ?? settings.responseVerbosity ?? "concise",
    cleanRussian: local?.cleanRussian ?? settings.cleanRussian ?? true,
    diagnosticMode: local?.diagnosticMode ?? settings.diagnosticMode ?? false,
  };
}

function normalizeLocal(partial: Partial<LocalApiSettings>): Partial<LocalApiSettings> {
  const next = { ...partial };
  if (partial.thinkingLevel) {
    next.reasoningMode = partial.thinkingLevel !== "NONE";
    if (next.reasoningMode) next.maxOutputTokens = 65536;
  } else if (partial.reasoningMode === true) {
    next.maxOutputTokens = 65536;
  }
  return next;
}

function attachmentChunk(
  upload: PendingAttachment,
  createTime: string,
): { chunk: Chunk; slot: AttachmentSlot } {
  const slot: AttachmentSlot = upload.kind === "image" ? "inlineImage" : "inlineFile";
  const chunk: Chunk = {
    role: "user",
    createTime,
    text: "",
    tokenCount: 0,
  };
  chunk[slot] = {
    mimeType: upload.upload.mimeType,
    displayName: upload.upload.name,
    _localAsset: {
      slot,
      kind: upload.kind,
      chunkIndex: -1,
      name: upload.upload.name,
      mimeType: upload.upload.mimeType,
      size: upload.upload.size,
      sizeLabel: upload.upload.sizeLabel,
      hasData: false,
      resolved: true,
      tempId: upload.upload.tempId,
      previewUrl: upload.upload.previewUrl,
      // сайдкей .docx: карточка документа и постраничный предпросмотр работают
      // сразу, до перезагрузки чата (эти поля не пишутся в JSON GAS)
      id: upload.upload.assetId ?? null,
      thumbUrl: upload.upload.thumbUrl ?? null,
      docxUrl: upload.upload.docxUrl ?? null,
      docxPagesUrl: upload.upload.docxPagesUrl ?? null,
      convertedFrom: upload.upload.convertedFrom ?? null,
    },
  };
  return { chunk, slot };
}

export const useAppStore = create<AppState>()((set, get) => ({
  chats: [],
  folder: "",
  chatDir: "",
  activeId: null,
  doc: null,
  settings: defaultSettings,
  settingsLoaded: false,
  loadingChats: false,
  loadingDoc: false,
  error: null,
  notice: null,
  saveState: "idle",
  dirty: false,
  models: [],
  modelsLoading: false,
  modelsError: null,
  modelsBaseUrl: "",
  tokenStats: null,
  tokenLoading: false,
  compaction: null,
  compactionLoading: false,
  urlContextItems: [],
  youtube: {},
  streaming: null,
  generating: false,
  draftText: "",
  uploadQueue: [],
  isHistoryOpen: false,
  incognitoActive: false,
  pythonMode: readPythonMode(),
  setPythonMode: (mode) => {
    localStorage.setItem(PYTHON_MODE_KEY, mode);
    set({ pythonMode: mode });
  },

  harnessEnabled: readHarnessEnabled(),
  setHarnessEnabled: (enabled) => {
    localStorage.setItem(HARNESS_ENABLED_KEY, enabled ? "on" : "off");
    set({ harnessEnabled: enabled });
  },
  steerHistory: {},
  appendSteerTurn: (chatId, question) => {
    const index = (get().steerHistory[chatId] ?? []).length;
    set((state) => ({
      steerHistory: {
        ...state.steerHistory,
        [chatId]: [...(state.steerHistory[chatId] ?? []), { question, lines: [], done: false }],
      },
    }));
    return index;
  },
  patchSteerTurn: (chatId, index, patch) =>
    set((state) => {
      const list = state.steerHistory[chatId];
      if (!list || !list[index]) return {};
      return {
        steerHistory: {
          ...state.steerHistory,
          [chatId]: list.map((turn, i) => (i === index ? patch(turn) : turn)),
        },
      };
    }),
  authStatus: null,
  harnessPreset: null,

  workspace: null,
  workspaceLoading: false,

  refreshWorkspace: async () => {
    const chatId = get().activeId;
    if (!chatId) {
      set({ workspace: null, workspaceLoading: false });
      return;
    }
    set({ workspaceLoading: true });
    try {
      const workspace = await api.getChatWorkspace(chatId);
      // чат мог смениться, пока шёл запрос
      if (get().activeId === chatId) set({ workspace, workspaceLoading: false });
    } catch {
      if (get().activeId === chatId) set({ workspace: null, workspaceLoading: false });
    }
  },

  pickWorkspace: async () => {
    if (!get().activeId) {
      set({ error: "Сначала откройте чат, чтобы привязать рабочую папку." });
      return;
    }
    set({ workspaceLoading: true, error: null });
    try {
      const picked = await api.pickWorkspaceFolder();
      if (picked.cancelled || !picked.ok) {
        set({ workspaceLoading: false });
        if (picked.error) set({ error: picked.error });
        return;
      }
      const workspace = await api.setChatWorkspace(get().activeId!, picked.folder);
      set({
        workspace,
        workspaceLoading: false,
        notice: `Рабочая папка привязана: ${workspace.dir}`,
      });
    } catch (error) {
      set({ error: errorMessage(error), workspaceLoading: false });
    }
  },

  detachWorkspace: async () => {
    const chatId = get().activeId;
    const dir = get().workspace?.dir;
    if (!chatId) return;
    try {
      await api.clearChatWorkspace(chatId);
      set({ workspace: null, notice: dir ? `Рабочая папка отключена: ${dir}` : "Рабочая папка отключена" });
    } catch (error) {
      set({ error: errorMessage(error) });
    }
  },

  restoreWorkspaceBackup: async () => {
    const chatId = get().activeId;
    if (!chatId || !get().workspace) return;
    try {
      const result = await api.restoreChatWorkspaceBackup(chatId);
      if (!result.ok) {
        set({ error: result.error || "Нет доступных бэкапов для отката." });
        return;
      }
      set({ notice: `Откат из ${result.backup}: восстановлено файлов — ${result.restored}` });
      void get().refreshWorkspace();
    } catch (error) {
      set({ error: errorMessage(error) });
    }
  },

  bootstrap: async () => {
    set({ loadingChats: true, error: null });
    try {
      const [settingsResponse, chatList] = await Promise.all([
        api.getSettings(),
        api.listChats("", true),
      ]);
      set({
        settings: settingsResponse.settings,
        settingsLoaded: true,
        chatDir: settingsResponse.chatDir,
        chats: chatList.chats,
        folder: chatList.folder,
        loadingChats: false,
      });
      // CLI-агент (Харнес): состояние доступа и пресет подгружаются отдельно —
      // гость получает 403 на /settings/harness, это не ошибка bootstrap.
      void api
        .getAuthStatus()
        .then((status) => set({ authStatus: status }))
        .catch(() => undefined);
      void api
        .getHarnessSettings()
        .then((harness) => set({ harnessPreset: harness.harnessPreset }))
        .catch(() => undefined);
      const lastId = localStorage.getItem(LAST_CHAT_KEY);
      const chosen = chatList.chats.find((chat) => chat.id === lastId) ?? chatList.chats[0];
      if (chosen) {
        await get().openChat(chosen.id);
        void get().loadModels(true);
      } else {
        set({ tokenStats: null });
      }
    } catch (error) {
      set({ error: errorMessage(error), loadingChats: false });
    }
  },

  loadChats: async (refresh = false) => {
    set({ loadingChats: true });
    try {
      const response = await api.listChats("", refresh);
      set({ chats: response.chats, folder: response.folder, loadingChats: false });
    } catch (error) {
      set({ error: errorMessage(error), loadingChats: false });
    }
  },

  selectChatDir: async () => {
    if (get().generating) get().stopGeneration();
    try {
      const response = await api.selectChatDir();
      if (response.cancelled || !response.ok) return;
      set({
        incognitoActive: false,
        chatDir: response.chatDir,
        folder: response.chatDir,
        chats: [],
        activeId: null,
        doc: null,
        tokenStats: null,
        urlContextItems: [],
        draftText: "",
        dirty: false,
        saveState: "idle",
        streaming: null,
        uploadQueue: [],
        workspace: null,
        error: null,
        notice: `Папка чатов: ${response.chatDir}`,
      });
      localStorage.removeItem(LAST_CHAT_KEY);
      await get().loadChats(true);
      const first = get().chats[0];
      if (first) await get().openChat(first.id);
    } catch (error) {
      set({ error: errorMessage(error) });
    }
  },

  queueFiles: (files) => {
    const list = Array.from(files);
    if (!list.length) return;
    if (!get().activeId) {
      set({ error: "Сначала откройте чат, чтобы прикрепить файлы." });
      return;
    }
    set((state) => ({ uploadQueue: [...state.uploadQueue, ...list] }));
  },

  clearUploadQueue: () => set({ uploadQueue: [] }),

  openChat: async (id) => {
    if (!get().generating && get().dirty) {
      const ok = await get().saveNow();
      if (!ok) return;
    }
    if (activeAbort) {
      activeAbort.abort();
      activeAbort = null;
    }
    if (saveTimer) {
      clearTimeout(saveTimer);
      saveTimer = null;
    }
    set({
      incognitoActive: false,
      activeId: id,
      loadingDoc: true,
      doc: null,
      error: null,
      notice: null,
      streaming: null,
      generating: false,
      tokenStats: null,
      compaction: null,
      urlContextItems: [],
      workspace: null,
      draftText: "",
    });
    localStorage.setItem(LAST_CHAT_KEY, id);
    try {
      const doc = await api.getChat(id);
      set({ doc, loadingDoc: false, saveState: "idle", dirty: false });
      localStorage.setItem(LAST_CHAT_KEY, doc.id);
      void get().refreshTokens();
      void get().refreshCompaction();
      void get().refreshUrlContext();
      void get().refreshWorkspace();
      const local = localSettingsFor(doc, get().settings);
      if (get().modelsBaseUrl !== local.baseUrl) {
        void get().loadModels(false);
      }
    } catch (error) {
      set({ error: errorMessage(error), loadingDoc: false });
    }
  },

  createChat: async (title, autoTitle = false) => {
    try {
      const doc = await api.createChat(title, autoTitle);
      set((state) => ({
        incognitoActive: false,
        doc,
        activeId: doc.id,
        chats: upsertSummary(state.chats, doc.summary),
        loadingDoc: false,
        error: null,
        notice: null,
        draftText: "",
        streaming: null,
        generating: false,
        dirty: false,
        compaction: null,
        workspace: null,
      }));
      localStorage.setItem(LAST_CHAT_KEY, doc.id);
      void get().refreshTokens();
      void get().refreshUrlContext();
      void get().loadModels(false);
    } catch (error) {
      set({ error: errorMessage(error) });
      throw error;
    }
  },

  // ── Режим «Инкогнито» (Шаг 4) ──

  startIncognito: () => {
    if (get().incognitoActive) return;
    // Останавливаем активную генерацию текущего чата: коллбэки SSE-потока
    // больше не должны применяться к store.
    if (get().generating) get().stopGeneration();
    if (activeAbort) {
      activeAbort.abort();
      activeAbort = null;
    }
    if (saveTimer) {
      clearTimeout(saveTimer);
      saveTimer = null;
    }
    if (tokenTimer) {
      clearTimeout(tokenTimer);
      tokenTimer = null;
    }
    // Эфемерный id не должен попасть в localStorage: F5 → bootstrap →
    // openChat(эфемерный) → 404. После перезагрузки откроем первый обычный чат.
    localStorage.removeItem(LAST_CHAT_KEY);
    pendingSteerMeta = null;
    pendingThreadPartial = null;
    const id = ephemeralChatId();
    const now = new Date().toISOString();
    const doc: ChatDocument = {
      id,
      title: "Инкогнито-чат",
      revision: "",
      summary: {
        id,
        title: "Инкогнито-чат",
        preview: "",
        model: "",
        messageCount: 0,
        thoughtCount: 0,
        attachmentCount: 0,
        gasTokens: 0,
        systemChars: 0,
        updatedAt: now,
        size: 0,
      },
      chat: {},
      requestKeys: [],
      snapshot: null,
    };
    set({
      incognitoActive: true,
      activeId: id,
      doc,
      loadingDoc: false,
      error: null,
      notice: "Режим инкогнито: история не сохраняется, память отключена.",
      streaming: null,
      generating: false,
      tokenStats: null,
      compaction: null,
      urlContextItems: [],
      workspace: null,
      draftText: "",
      dirty: false,
      saveState: "idle",
    });
  },

  stopIncognito: () => {
    if (!get().incognitoActive) return;
    if (get().generating) get().stopGeneration();
    if (saveTimer) {
      clearTimeout(saveTimer);
      saveTimer = null;
    }
    pendingSteerMeta = null;
    pendingThreadPartial = null;
    // Мета рабочей папки эфемерного id — временный кэш (не история): сносим
    // best-effort, чтобы не копить сироты в data/workspace_meta/.
    const ephemeralId = get().doc?.id;
    if (ephemeralId) void api.clearChatWorkspace(ephemeralId).catch(() => undefined);
    localStorage.removeItem(LAST_CHAT_KEY);
    set({
      incognitoActive: false,
      activeId: null,
      doc: null,
      loadingDoc: false,
      error: null,
      notice: "Инкогнито-чат закрыт — история не сохранена.",
      streaming: null,
      generating: false,
      tokenStats: null,
      compaction: null,
      urlContextItems: [],
      workspace: null,
      draftText: "",
      dirty: false,
      saveState: "idle",
    });
    // Временный чат НЕ сохраняется автоматически: переходим к первому чату
    // списка (или остаёмся без чата).
    const first = get().chats[0];
    if (first) void get().openChat(first.id);
  },

  toggleIncognito: () => {
    if (get().incognitoActive) get().stopIncognito();
    else get().startIncognito();
  },

  saveTemporaryChat: async () => {
    const doc = get().doc;
    if (!doc || !get().incognitoActive) return false;
    const chunks = doc.chat.chunkedPrompt?.chunks ?? [];
    const hasMessage = chunks.some(
      (chunk) =>
        chunk &&
        !isThought(chunk) &&
        (chunk.role === "user" || chunk.role === "model") &&
        Boolean(String(chunk.text || "").trim() || chunk.inlineImage || chunk.inlineFile),
    );
    if (!hasMessage) {
      set({ notice: "Пока нечего сохранять: в инкогнито-чате нет сообщений" });
      return false;
    }
    try {
      // Заголовок не шлём: бэкенд выведет его из первого пользовательского
      // сообщения (или поставит «Инкогнито-чат»).
      const saved = await api.persistTemporaryChat(
        doc.id,
        doc.chat,
        undefined,
        doc.snapshot ?? null,
      );
      set((state) => ({
        incognitoActive: false,
        doc: saved,
        activeId: saved.id,
        chats: upsertSummary(state.chats, saved.summary),
        dirty: false,
        saveState: "saved",
        streaming: null,
        generating: false,
        error: null,
        notice: "Временный чат сохранён в историю чатов",
      }));
      localStorage.setItem(LAST_CHAT_KEY, saved.id);
      void get().refreshTokens();
      // Мета рабочей папки перенесена бэкендом на новый id — перечитываем.
      void get().refreshWorkspace();
      void get().refreshUrlContext();
      return true;
    } catch (error) {
      set({ error: errorMessage(error) });
      return false;
    }
  },

  renameActive: async (title) => {
    const doc = get().doc;
    if (!doc) return;
    try {
      const renamed = await api.renameChat(doc.id, title);
      set((state) => ({
        doc: renamed,
        activeId: renamed.id,
        chats: upsertSummary(
          state.chats.filter((chat) => chat.id !== doc.id),
          renamed.summary,
        ),
      }));
      localStorage.setItem(LAST_CHAT_KEY, renamed.id);
    } catch (error) {
      set({ error: errorMessage(error) });
    }
  },

  deleteChat: async (id) => {
    if (activeAbort) {
      activeAbort.abort();
      activeAbort = null;
    }
    if (saveTimer) {
      clearTimeout(saveTimer);
      saveTimer = null;
    }
    try {
      await api.deleteChat(id);
      const remaining = get().chats.filter((chat) => chat.id !== id);
      set({
        chats: remaining,
        generating: false,
        streaming: null,
        error: null,
        notice: "Чат перемещён в корзину",
      });
      if (get().activeId === id) {
        localStorage.removeItem(LAST_CHAT_KEY);
        if (remaining[0]) {
          await get().openChat(remaining[0].id);
        } else {
          set({
            activeId: null,
            doc: null,
            tokenStats: null,
            compaction: null,
            draftText: "",
            dirty: false,
            saveState: "idle",
          });
        }
      }
    } catch (error) {
      set({ error: errorMessage(error) });
    }
  },

  setError: (message) => set({ error: message }),
  setNotice: (message) => set({ notice: message }),
  setHistoryOpen: (open) => set({ isHistoryOpen: open }),

  setDraftText: (text) => {
    set({ draftText: text });
    const doc = get().doc;
    if (doc) {
      if (tokenTimer) clearTimeout(tokenTimer);
      tokenTimer = setTimeout(() => void get().refreshTokens(), 450);
    }
  },

  refreshTokens: async () => {
    const doc = get().doc;
    if (!doc) {
      set({ tokenStats: null, tokenLoading: false });
      return;
    }
    const inputs = tokenInputs(doc.chat, get().draftText);
    const settings = localSettingsFor(doc, get().settings);
    const seq = ++tokenRequestSeq;
    if (tokenAbort) tokenAbort.abort();
    tokenAbort = new AbortController();
    set({ tokenLoading: true });
    try {
      const stats = await api.countTokens({
        ...inputs,
        chatId: doc.id,
        urlContext: settings.urlContext,
      });
      if (seq === tokenRequestSeq) set({ tokenStats: stats, tokenLoading: false });
    } catch {
      if (seq === tokenRequestSeq) set({ tokenLoading: false });
    }
  },

  refreshCompaction: async () => {
    // Инкогнито: компакция — дисковая память чата, для эфемерного чата не нужна.
    if (get().incognitoActive) {
      set({ compaction: null, compactionLoading: false });
      return;
    }
    const id = get().activeId;
    if (!id) {
      set({ compaction: null, compactionLoading: false });
      return;
    }
    set({ compactionLoading: true });
    try {
      const res = await api.getCompaction(id);
      if (get().activeId === id) set({ compaction: res.compaction, compactionLoading: false });
    } catch {
      // панель токенов не должна падать из-за недоступности данных компакт-файла
      if (get().activeId === id) set({ compaction: null, compactionLoading: false });
    }
  },

  compactNow: async () => {
    if (get().incognitoActive) {
      set({ notice: "Сжатие недоступно в режиме инкогнито" });
      return false;
    }
    const id = get().activeId;
    if (!id) return false;
    set({ compactionLoading: true });
    try {
      const res = await api.compactChat(id);
      set({ compaction: res.compaction, compactionLoading: false });
      set({
        notice: `Сжатие выполнено: ${res.compaction.originalTokens} → ${res.compaction.compactedTokens} ток.`,
      });
      void get().refreshTokens();
      return true;
    } catch (error) {
      set({ compactionLoading: false, error: errorMessage(error) });
      return false;
    }
  },

  saveCompaction: async (payload) => {
    if (get().incognitoActive) {
      set({ notice: "Договорённости не сохраняются в режиме инкогнито" });
      return false;
    }
    const id = get().activeId;
    if (!id) return false;
    try {
      const res = await api.saveCompaction(id, payload);
      set({ compaction: res.compaction, notice: "Договорённости сохранены" });
      void get().refreshTokens();
      return true;
    } catch (error) {
      set({ error: errorMessage(error) });
      return false;
    }
  },

  resetCompaction: async () => {
    if (get().incognitoActive) return;
    const id = get().activeId;
    if (!id) return;
    try {
      await api.deleteCompaction(id);
      set({ compaction: null, notice: "Сжатие сброшено" });
      void get().refreshTokens();
    } catch (error) {
      set({ error: errorMessage(error) });
    }
  },

  togglePin: async (index) => {
    if (get().incognitoActive) {
      set({ notice: "Закрепление сообщений недоступно в режиме инкогнито" });
      return;
    }
    const id = get().activeId;
    if (!id) return;
    try {
      const res = await api.pinMessage(id, index);
      set((state) => ({
        compaction: state.compaction
          ? { ...state.compaction, pinnedIndices: res.pinnedIndices }
          : state.compaction,
      }));
      void get().refreshTokens();
    } catch (error) {
      set({ error: errorMessage(error) });
    }
  },

  refreshUrlContext: async () => {
    // Инкогнито: чата на диске нет — GET url-context дал бы 404-шум.
    if (get().incognitoActive) {
      set({ urlContextItems: [] });
      return;
    }
    const doc = get().doc;
    if (!doc) {
      set({ urlContextItems: [] });
      return;
    }
    try {
      const { items } = await api.getUrlContext(doc.id);
      if (get().doc?.id === doc.id) set({ urlContextItems: items });
    } catch {
      /* список обновится при следующем сохранении/открытии */
    }
  },

  setUrlExcluded: async (urlId, excluded) => {
    const doc = get().doc;
    if (!doc) return;
    set((state) => ({
      urlContextItems: state.urlContextItems.map((item) =>
        item.urlId === urlId ? { ...item, excluded } : item,
      ),
    }));
    // Инкогнито: список живёт только в этой вкладке — на диск не пишем.
    if (get().incognitoActive) return;
    try {
      await api.setUrlExcluded(doc.id, urlId, excluded);
      void get().refreshTokens();
    } catch (error) {
      set({ error: errorMessage(error) });
      void get().refreshUrlContext();
    }
  },

  // ─── YouTube/Shorts (этап 4) ───────────────────────────────────────────────
  // GET /api/youtube/{id} читает только локальный кэш: 404 = «не разобрано».
  // Полный текст транскрипта (text/segments) в store не храним — только сводку.

  probeYoutube: async (videoId) => {
    if (get().youtube[videoId]) return; // один GET на видео за сессию приложения
    set((state) => ({
      youtube: { ...state.youtube, [videoId]: { status: "loading", video: null } },
    }));
    try {
      const video = await api.getYoutubeVideo(videoId);
      set((state) => ({
        youtube: { ...state.youtube, [videoId]: { status: "cached", video: stripYoutubeVideo(video) } },
      }));
    } catch (error) {
      if (error instanceof ApiError && error.status === 404) {
        set((state) => ({
          youtube: { ...state.youtube, [videoId]: { status: "uncached", video: null } },
        }));
      } else {
        // Сетевой сбой: запись чистим, чтобы следующий рендер повторил проб.
        set((state) => {
          const next = { ...state.youtube };
          delete next[videoId];
          return { youtube: next };
        });
        set({ error: errorMessage(error) });
      }
    }
  },

  refreshYoutube: async (videoId) => {
    try {
      const video = await api.getYoutubeVideo(videoId);
      set((state) => ({
        youtube: { ...state.youtube, [videoId]: { status: "cached", video: stripYoutubeVideo(video) } },
      }));
    } catch (error) {
      if (error instanceof ApiError && error.status === 404) {
        set((state) => ({
          youtube: { ...state.youtube, [videoId]: { status: "uncached", video: null } },
        }));
      } else {
        set({ error: errorMessage(error) });
      }
    }
  },

  parseYoutube: async (videoId, mode = "auto", forceRefresh = false, startSec = null, endSec = null) => {
    set((state) => ({
      youtube: {
        ...state.youtube,
        [videoId]: { status: "loading", video: state.youtube[videoId]?.video ?? null },
      },
    }));
    try {
      const result = await api.parseYoutube(
        youtubeWatchUrl(videoId),
        mode,
        forceRefresh,
        startSec,
        endSec,
      );
      await get().refreshYoutube(videoId);
      const title = result.meta.title || videoId;
      const tokens = (result.transcript?.tokenCount ?? 0).toLocaleString("ru-RU");
      const range =
        startSec === null && endSec === null
          ? ""
          : ` · отрезок ${formatTimecode(startSec ?? 0)}–${endSec === null ? "конца" : formatTimecode(endSec)}`;
      set({ notice: `Видео «${title}» загружено в контекст · транскрипт ≈${tokens} ток.${range}` });
      void get().refreshTokens();
      return true;
    } catch (error) {
      set((state) => ({
        youtube: { ...state.youtube, [videoId]: { status: "uncached", video: null } },
      }));
      set({ error: errorMessage(error) });
      return false;
    }
  },

  extractYoutubeFrames: async (videoId, startSec = null, endSec = null) => {
    try {
      // max_frames/min_interval_sec — значения по умолчанию API (undefined = default)
      const result = await api.extractYoutubeFrames(videoId, undefined, undefined, startSec, endSec);
      await get().refreshYoutube(videoId);
      const tokens = (result.tokenCount ?? 0).toLocaleString("ru-RU");
      const range =
        startSec === null && endSec === null
          ? ""
          : ` · отрезок ${formatTimecode(startSec ?? 0)}–${endSec === null ? "конца" : formatTimecode(endSec)}`;
      set({ notice: `Нарезано кадров: ${result.frames.length} · кадры ≈${tokens} ток.${range}` });
      void get().refreshTokens();
      return true;
    } catch (error) {
      set({ error: errorMessage(error) });
      return false;
    }
  },

  captureYoutubeFrame: async (videoId, timestampSec) => {
    try {
      const result = await api.captureYoutubeFrame(videoId, timestampSec);
      await get().refreshYoutube(videoId);
      const tokens = (result.tokenCount ?? 0).toLocaleString("ru-RU");
      set({ notice: `Кадр [${result.frame.timecode}] добавлен · кадры ≈${tokens} ток.` });
      void get().refreshTokens();
      return true;
    } catch (error) {
      set({ error: errorMessage(error) });
      return false;
    }
  },

  uploadYoutubeFrame: async (videoId, file, timestampSec) => {
    try {
      const result = await api.uploadYoutubeFrame(videoId, file, timestampSec);
      await get().refreshYoutube(videoId);
      const tokens = (result.tokenCount ?? 0).toLocaleString("ru-RU");
      set({ notice: `Скриншот [${result.frame.timecode}] добавлен · кадры ≈${tokens} ток.` });
      void get().refreshTokens();
      return true;
    } catch (error) {
      set({ error: errorMessage(error) });
      return false;
    }
  },

  deleteYoutubeFrame: async (videoId, frameId) => {
    try {
      const result = await api.deleteYoutubeFrame(videoId, frameId);
      await get().refreshYoutube(videoId);
      set({ notice: "Кадр удалён" });
      void get().refreshTokens();
      return true;
    } catch (error) {
      set({ error: errorMessage(error) });
      return false;
    }
  },

  saveNow: async () => {
    // Инкогнито: история живёт только в памяти вкладки — писать на диск нечего.
    if (get().incognitoActive) return true;
    if (savePromise) {
      saveQueued = true;
      return savePromise;
    }
    if (saveTimer) {
      clearTimeout(saveTimer);
      saveTimer = null;
    }
    const doc = get().doc;
    if (!doc) return true;
    if (get().generating) return false;

    savePromise = (async () => {
      let ok = true;
      do {
        saveQueued = false;
        const current = get().doc;
        if (!current) return false;
        const snapshot = JSON.stringify(current.chat);
        set({ saveState: "saving" });
        try {
          const saved = await api.saveChat(current.id, current.chat);
          const after = get().doc;
          const unchanged = Boolean(after && JSON.stringify(after.chat) === snapshot);
          set((state) => ({
            doc: unchanged ? saved : state.doc,
            saveState: unchanged ? "saved" : "idle",
            dirty: unchanged ? false : state.dirty,
            chats: upsertSummary(state.chats, saved.summary),
            error: null,
          }));
          if (unchanged) localStorage.setItem(LAST_CHAT_KEY, saved.id);
          if (unchanged) void get().refreshUrlContext();
          if (savedTimer) clearTimeout(savedTimer);
          savedTimer = setTimeout(() => {
            if (get().saveState === "saved") set({ saveState: "idle" });
          }, 1800);
        } catch (error) {
          set({ saveState: "error", dirty: true, error: errorMessage(error) });
          ok = false;
          break;
        }
      } while (saveQueued);
      return ok;
    })();

    try {
      return await savePromise;
    } finally {
      savePromise = null;
    }
  },

  scheduleSave: (delay = 700) => {
    // Инкогнито: отложенное сохранение не нужно — документа на диске нет.
    if (get().incognitoActive) return;
    if (saveTimer) clearTimeout(saveTimer);
    saveTimer = setTimeout(() => {
      saveTimer = null;
      void get().saveNow();
    }, delay);
  },

  updateChat: (mutator, options) => {
    const doc = get().doc;
    if (!doc) return;
    const chat = cloneChat(doc.chat);
    mutator(chat);
    if (get().incognitoActive) {
      // Инкогнито: мутация только in-memory — без dirty/saveState и без
      // планирования записи (счёту токенов пересчёт нужен как обычно).
      set({ doc: { ...doc, chat } });
      if (tokenTimer) clearTimeout(tokenTimer);
      tokenTimer = setTimeout(() => void get().refreshTokens(), 500);
      return;
    }
    set({
      doc: { ...doc, chat },
      dirty: true,
      saveState: "idle",
    });
    if (tokenTimer) clearTimeout(tokenTimer);
    tokenTimer = setTimeout(() => void get().refreshTokens(), 500);
    if (options?.save !== false) get().scheduleSave();
  },

  updateChunkText: (index, text) => {
    get().updateChat((chat) => {
      const chunks = chat.chunkedPrompt?.chunks;
      const chunk = chunks?.[index];
      if (!chunk) return;
      chunk.text = text;
      chunk.tokenCount = estimateTokens(text);
      if (isThought(chunk)) {
        chunk.parts = text.trim() ? [{ text, thought: true }] : [];
      } else if (chunk.role === "model") {
        chunk.parts = text.trim() ? [{ text }] : [];
      }
    });
  },

  deleteFrames: (indices) => {
    const remove = new Set(indices);
    get().updateChat((chat) => {
      const chunks = chat.chunkedPrompt?.chunks;
      if (!chunks) return;
      chat.chunkedPrompt!.chunks = chunks.filter((_, index) => !remove.has(index));
    });
  },

  deleteAttachment: (index, slot) => {
    get().updateChat((chat) => {
      const chunks = chat.chunkedPrompt?.chunks;
      const chunk = chunks?.[index];
      if (!chunk) return;
      delete chunk[slot];
      const stillHasAttachment = [
        "driveImage",
        "inlineImage",
        "driveVideo",
        "youtubeVideo",
        "driveDocument",
        "inlineFile",
      ].some((key) => Boolean(chunk[key]));
      const hasOther =
        String(chunk.text || "").trim() ||
        chunk.executableCode ||
        chunk.codeExecutionResult ||
        chunk.errorMessage;
      if (!stillHasAttachment && !hasOther) {
        chat.chunkedPrompt!.chunks = chunks!.filter((_, chunkIndex) => chunkIndex !== index);
      }
    });
  },

  bindAttachment: (index, slot, localName, details) => {
    get().updateChat((chat) => {
      const chunk = chat.chunkedPrompt?.chunks?.[index];
      const attachment = chunk?.[slot];
      if (!attachment) return;
      attachment.localPath = localName;
      attachment.displayName = localName;
      if (attachment._localAsset) {
        attachment._localAsset.localPath = localName;
        attachment._localAsset.name = localName;
        attachment._localAsset.resolved = true;
        if (details?.size) {
          attachment._localAsset.size = details.size;
          attachment._localAsset.sizeLabel = formatBytes(details.size);
        }
        if (details?.mimeType) attachment._localAsset.mimeType = details.mimeType;
      }
    });
  },

  setSystemInstruction: (text) => {
    get().updateChat((chat) => {
      if (!chat.systemInstruction || typeof chat.systemInstruction !== "object") {
        chat.systemInstruction = { text: "" };
      }
      chat.systemInstruction.text = text;
    });
  },

  updateLocalApi: (partial) => {
    // Динамические уровни мышления: при смене модели автоматически подхватываем
    // её thinkingLevels (неподдерживаемый уровень → "HIGH", модель без
    // reasoning → "NONE").
    let next: Partial<LocalApiSettings> = { ...partial };
    if (next.model !== undefined) {
      const merged = { ...get().settings, ...next };
      const currentLevel = resolveThinkingLevel(get().doc, merged);
      const fallback = thinkingLevelForModel(next.model, get().models, currentLevel);
      if (fallback) next.thinkingLevel = fallback;
    }
    const normalized = normalizeLocal(next);
    get().updateChat((chat) => {
      const runSettings = chat.runSettings ?? {};
      const local = runSettings.localApi ?? {};
      runSettings.localApi = { ...local, ...normalized };
      if (normalized.thinkingLevel) {
        runSettings.thinkingLevel = GAS_THINKING_BY_LEVEL[normalized.thinkingLevel];
      }
      runSettings.temperature = localSettingsFor(
        { ...get().doc!, chat },
        { ...get().settings, ...normalized },
      ).temperature;
      chat.runSettings = runSettings;
    });
    set((state) => ({ settings: { ...state.settings, ...normalized } }));
    void get().updateGlobalSettings(normalized);
    if (partial.baseUrl && partial.baseUrl !== get().modelsBaseUrl) {
      set({ models: [], modelsError: null });
      void get().loadModels(true);
    }
  },

  updateGlobalSettings: async (partial) => {
    set((state) => ({ settings: { ...state.settings, ...partial } }));
    try {
      const response = await api.updateSettings(partial);
      set({ settings: response.settings, chatDir: response.chatDir });
    } catch (error) {
      set({ error: errorMessage(error) });
    }
  },

  saveApiKey: async (key) => {
    try {
      const response = await api.updateSettings({ apiKey: key });
      set({ settings: response.settings, error: null });
      void get().loadModels(true);
      return true;
    } catch (error) {
      set({ error: errorMessage(error) });
      return false;
    }
  },

  clearApiKey: async () => {
    try {
      const response = await api.updateSettings({ clearApiKey: true });
      set({ settings: response.settings, error: null });
      void get().loadModels(true);
    } catch (error) {
      set({ error: errorMessage(error) });
    }
  },

  loadModels: async (force = false, autoSelectFirst = false) => {
    const doc = get().doc;
    const local = localSettingsFor(doc, get().settings);
    if (!force && get().models.length && get().modelsBaseUrl === local.baseUrl) return;
    set({ modelsLoading: true, modelsError: null });
    try {
      const response = await api.getModels(local.baseUrl);
      set({ models: response.models, modelsBaseUrl: response.baseUrl, modelsLoading: false });
      const currentModel = doc?.chat.runSettings?.localApi?.model || get().settings.model;
      const first = response.models[0];
      const missing = Boolean(currentModel) && !response.models.some((m) => m.id === currentModel);
      if (first && (!currentModel || (autoSelectFirst && missing))) {
        if (doc) get().updateLocalApi({ model: first.id });
        else void get().updateGlobalSettings({ model: first.id });
      }
    } catch (error) {
      set({ modelsError: errorMessage(error), modelsLoading: false, models: [] });
    }
  },

  sendMessage: async (text, attachments, options) => {
    const doc = get().doc;
    if (!doc) return;
    const trimmed = text.trim();
    if (!trimmed && !attachments.length) return;

    const chunks = doc.chat.chunkedPrompt?.chunks ?? [];
    const oldLength = chunks.length;
    const now = Date.now();
    const newChunks: Chunk[] = [];

    const first: Chunk = {
      role: "user",
      text: trimmed,
      createTime: new Date(now).toISOString(),
      tokenCount: estimateTokens(trimmed),
    };
    if (attachments[0]) {
      const { slot, chunk } = attachmentChunk(attachments[0], first.createTime!);
      first[slot] = chunk[slot];
    }
    newChunks.push(first);
    for (let index = 1; index < attachments.length; index += 1) {
      const time = new Date(now + index).toISOString();
      const { chunk } = attachmentChunk(attachments[index], time);
      newChunks.push(chunk);
    }

    get().updateChat(
      (chat) => {
        if (!chat.chunkedPrompt) chat.chunkedPrompt = { chunks: [] };
        chat.chunkedPrompt.chunks = [...(chat.chunkedPrompt.chunks ?? []), ...newChunks];
      },
      { save: false },
    );
    set({ draftText: "" });
    const ok = await get().saveNow();
    if (!ok) {
      set({ error: get().error || "Не удалось сохранить сообщение перед генерацией" });
      return;
    }
    if (options?.generate === false) {
      set({ notice: "Сообщение добавлено и сохранено без генерации" });
      void get().refreshTokens();
      return;
    }
    // Шаг 6.4: флаг useGlobalMemory одноразовый — только на эту генерацию.
    await get().regenerateFrom(oldLength + newChunks.length - 1, {
      useGlobalMemory: Boolean(options?.useGlobalMemory),
    });
  },

  regenerateFrom: async (startIndex, options) => {
    const doc = get().doc;
    if (!doc) return;
    if (get().generating) return;
    if (get().dirty) {
      const ok = await get().saveNow();
      if (!ok) return;
    }
    const chunks = get().doc?.chat.chunkedPrompt?.chunks ?? [];
    const cutoff = truncationCutoff(chunks, startIndex);
    const settings = localSettingsFor(get().doc, get().settings);
    if (!settings.model) {
      set({ error: "Выберите модель локального API в правой панели." });
      return;
    }

    if (saveTimer) {
      clearTimeout(saveTimer);
      saveTimer = null;
    }
    if (activeAbort) activeAbort.abort();
    const controller = new AbortController();
    activeAbort = controller;
    // seq: если пользователь прервал генерацию (steer) и запустил новую —
    // коллбэки этого потока игнорируются.
    const seq = ++streamSeq;
    const chatId = get().doc!.id;
    // Инкогнито (Шаг 4): чат живёт только в памяти вкладки — полный документ
    // уходит в теле запроса (бэкенд не читает/не пишет диск), а одноразовые
    // steer-флаги («Хватит думать» и пр.) — из ответа POST /steer через
    // модульный pendingSteerMeta (чат-меты на диске для эфемерного чата нет).
    const incognito = Boolean(get().incognitoActive);
    const steerMeta = incognito ? pendingSteerMeta : null;
    pendingSteerMeta = null;
    set({
      generating: true,
      error: null,
      notice: null,
      streaming: {
        reasoning: "",
        content: "",
        startedAt: Date.now(),
        model: settings.model,
        cutoffIndex: cutoff,
        removedCount: 0,
        search: null,
        pythonRuns: [],
        harnessRuns: [],
        searchEnabled: false,
      },
    });

    try {
      await streamGenerate(
        chatId,
        {
          startIndex,
          settings,
          useGlobalMemory: Boolean(options?.useGlobalMemory),
          pythonMode: get().pythonMode,
          harnessEnabled: get().harnessEnabled,
          ...(incognito
            ? { incognito: true, chat: doc.chat, steerMeta: steerMeta ?? undefined }
            : {}),
        },
        {
          onEvent: (event: GenerateEvent) => {
            if (seq !== streamSeq) return;
            if (event.type === "start") {
              set((state) => ({
                streaming: state.streaming
                  ? {
                      ...state.streaming,
                      model: event.model,
                      removedCount: event.removedCount,
                      startedAt: Date.parse(event.startedAt) || state.streaming.startedAt,
                      // Этап 2: плашка «Ищу в сети…» только если поиск реально включён.
                      searchEnabled: Boolean(event.searchEnabled),
                    }
                  : null,
              }));
              return;
            }
            if (event.type === "trace_step") {
              set((state) => {
                if (!state.streaming) return {};
                const prev: SearchProgress = state.streaming.search ?? {
                  mode: "auto",
                  phase: "start",
                  round: 0,
                  maxRounds: 1,
                  queries: [],
                  sources: [],
                  totalSources: 0,
                };
                const steps = [...(prev.traceSteps ?? []), event];
                return {
                  streaming: { ...state.streaming, search: { ...prev, traceSteps: steps } },
                };
              });
              return;
            }
            if (
              event.type === "search_start" ||
              event.type === "search_round" ||
              event.type === "search_done" ||
              event.type === "search_error"
            ) {
              set((state) => {
                if (!state.streaming) return {};
                const prev: SearchProgress = state.streaming.search ?? {
                  mode: "auto",
                  phase: "start",
                  round: 0,
                  maxRounds: 1,
                  queries: [],
                  sources: [],
                  totalSources: 0,
                };
                let search: SearchProgress;
                if (event.type === "search_start") {
                  search = {
                    ...prev,
                    mode: event.mode,
                    phase: "start",
                    round: event.round,
                    maxRounds: event.maxRounds,
                  };
                } else if (event.type === "search_round") {
                  search = {
                    ...prev,
                    phase: "round",
                    round: event.round,
                    queries: [...prev.queries, ...event.queries],
                    totalSources: event.totalSources,
                  };
                } else if (event.type === "search_done") {
                  search = {
                    ...prev,
                    phase: "done",
                    round: event.round,
                    queries: event.queries,
                    sources: event.sources,
                    totalSources: event.sources.length,
                    // Медиа-карточки (videos / images) для фронтенда.
                    media: event.media ?? {},
                    // Витрина «Вайб-шопинг»: карточки товаров + флаг капчи.
                    products: event.products ?? [],
                    captchaRequired: Boolean(event.captcha_required),
                  };
                } else {
                  search = { ...prev, phase: "error", message: event.message };
                }
                return { streaming: { ...state.streaming, search } };
              });
              return;
            }
            if (event.type === "python_start") {
              set((state) => {
                if (!state.streaming) return {};
                const run: PythonRun = {
                  attempt: event.attempt,
                  code: event.code,
                  success: false,
                  stdout: "",
                  stderr: "",
                  durationMs: 0,
                  images: [],
                  outputFiles: [],
                  running: true,
                };
                return {
                  streaming: { ...state.streaming, pythonRuns: [...state.streaming.pythonRuns, run] },
                };
              });
              return;
            }
            if (event.type === "python_result") {
              set((state) => {
                if (!state.streaming) return {};
                const { type, ...run } = event;
                const prev = state.streaming.pythonRuns;
                const idx = prev.findIndex((r) => r.attempt === run.attempt);
                const pythonRuns =
                  idx >= 0
                    ? prev.map((r, i) => (i === idx ? { ...r, ...run, running: false } : r))
                    : [...prev, { ...run, running: false }];
                return { streaming: { ...state.streaming, pythonRuns } };
              });
              // Шаг 8.1: после запуска в рабочей папке появляется новый бэкап/файлы — обновляем plate.
              if (get().workspace) void get().refreshWorkspace();
              return;
            }
            // ── CLI-агент (Харнес): живая карточка запуска в StreamingMessage ──
            if (event.type === "harness_start") {
              set((state) => {
                if (!state.streaming) return {};
                const run: HarnessRun = {
                  attempt: event.attempt,
                  preset: event.preset,
                  workspace: event.workspace,
                  prompt: event.prompt,
                  success: false,
                  error: "",
                  output: "",
                  durationMs: 0,
                  running: true,
                };
                return {
                  streaming: { ...state.streaming, harnessRuns: [...state.streaming.harnessRuns, run] },
                };
              });
              return;
            }
            if (event.type === "harness_log") {
              set((state) => {
                if (!state.streaming) return {};
                const prev = state.streaming.harnessRuns;
                const idx = prev.findIndex((r) => r.attempt === event.attempt);
                // Живой лог — также в шаг Live Trace «Запуск CLI-агента»
                // (тот же attempt; завершённый шаг уже несёт durationMs).
                const search = state.streaming.search;
                let target = -1;
                if (search?.traceSteps?.length) {
                  for (let i = search.traceSteps.length - 1; i >= 0; i -= 1) {
                    const step = search.traceSteps[i];
                    if (
                      step.name === "harness_run" &&
                      step.attempt === event.attempt &&
                      step.durationMs === undefined
                    ) {
                      target = i;
                      break;
                    }
                  }
                }
                if (idx < 0 && target < 0) return {};
                const harnessRuns =
                  idx >= 0
                    ? prev.map((r, i) =>
                        i === idx
                          ? { ...r, output: `${r.output}${r.output ? "\n" : ""}${event.line}` }
                          : r,
                      )
                    : prev;
                const nextSearch =
                  target >= 0 && search
                    ? {
                        ...search,
                        traceSteps: (search.traceSteps ?? []).map((step, i) =>
                          i === target
                            ? {
                                ...step,
                                output: `${step.output ?? ""}${step.output ? "\n" : ""}${event.line}`,
                              }
                            : step,
                        ),
                      }
                    : search;
                return { streaming: { ...state.streaming, harnessRuns, search: nextSearch } };
              });
              return;
            }
            if (event.type === "harness_session") {
              // Обнаружен session_id opencode запуска: сохраняем в карточку —
              // панель «Вклиниться в агента» использует его для продолжения.
              set((state) => {
                if (!state.streaming) return {};
                const prev = state.streaming.harnessRuns;
                const idx = prev.findIndex((r) => r.attempt === event.attempt);
                if (idx < 0) return {};
                const harnessRuns = prev.map((r, i) =>
                  i === idx ? { ...r, sessionId: event.sessionId } : r,
                );
                return { streaming: { ...state.streaming, harnessRuns } };
              });
              return;
            }
            if (event.type === "harness_result") {
              set((state) => {
                if (!state.streaming) return {};
                const { type, ...run } = event;
                const prev = state.streaming.harnessRuns;
                const idx = prev.findIndex((r) => r.attempt === run.attempt);
                const harnessRuns =
                  idx >= 0
                    ? prev.map((r, i) => (i === idx ? { ...r, ...run, running: false } : r))
                    : [...prev, { ...run, running: false }];
                return { streaming: { ...state.streaming, harnessRuns } };
              });
              // Агент работал в реальной папке — обновляем plate рабочей папки.
              if (get().workspace) void get().refreshWorkspace();
              return;
            }
            if (event.type === "reasoning_delta") {
              set((state) => ({
                streaming: state.streaming
                  ? { ...state.streaming, reasoning: state.streaming.reasoning + event.text }
                  : null,
              }));
              return;
            }
            if (event.type === "content_delta") {
              set((state) => ({
                streaming: state.streaming
                  ? { ...state.streaming, content: state.streaming.content + event.text }
                  : null,
              }));
              return;
            }
            if (event.type === "steered") {
              // Бэкенд прервал поток по запросу steer и сохранил частичный результат.
              set({ generating: false, streaming: null });
              return;
            }
            if (event.type === "error") {
              set({ generating: false, streaming: null });
              if (incognito) {
                // Инкогнито: чата на бэкенде нет — openChat(chatId) дал бы 404,
                // показываем ошибку напрямую (эфемерный документ не трогаем).
                set({ error: event.message });
                return;
              }
              void get()
                .openChat(chatId)
                .then(() => set({ error: event.message }));
              return;
            }
            if (event.type === "done") {
              const traceSteps = get().streaming?.search?.traceSteps ?? [];
              if (incognito) {
                applyDoneIncognito(event, chatId, traceSteps, set);
              } else {
                applyDone(event, chatId, set);
                if (traceSteps.length) {
                  set((state) => ({
                    doc: state.doc
                      ? {
                          ...state.doc,
                          trace: { key: event.requestKeys?.[0] ?? "", steps: traceSteps },
                        }
                      : state.doc,
                  }));
                }
              }
              set({ generating: false, streaming: null, notice: event.warning || null });
              void get().refreshTokens();
              // Инкогнито: GET url-context для эфемерного id дал бы 404-шум.
              if (!incognito) void get().refreshUrlContext();
            }
          },
        },
        controller.signal,
      );
    } catch (error) {
      if (seq !== streamSeq) return;
      if ((error as DOMException)?.name === "AbortError") {
        set({ generating: false, streaming: null, notice: "Генерация остановлена" });
      } else {
        const message = errorMessage(error);
        set({ generating: false, streaming: null });
        if (incognito) {
          // Инкогнито: перечитывать нечего (эфемерного чата на диске нет) —
          // просто показываем ошибку, оставляя историю вкладки нетронутой.
          set({ error: message });
        } else {
          void get()
            .openChat(chatId)
            .then(() => set({ error: message }));
        }
      }
    } finally {
      if (activeAbort === controller) activeAbort = null;
    }
  },

  stopGeneration: () => {
    streamSeq += 1;
    if (activeAbort) {
      activeAbort.abort();
      activeAbort = null;
    }
    const chatId = get().activeId;
    // «Остановить» отбрасывает частичный буфер «Обсудить в мыслях»:
    // семантика кнопки — незавершённый ответ пропадает.
    pendingThreadPartial = null;
    // Мгновенная остановка на бэкенде: abort() SSE-соединения может дойти до
    // Uvicorn с задержкой, поэтому параллельно шлём POST /cancel (keepalive —
    // запрос переживёт закрытие страницы): бэкенд сразу выставляет cancel-флаг,
    // harness_cancel_event и убивает дерево процессов CLI-агента taskkill /F /T.
    // Инкогнито: эндпоинт работает по in-memory реестрам (_ACTIVE_STREAMS /
    // _HARNESS_WINDOWS) — эфемерный id в них есть, вызов сохраняем.
    if (chatId) {
      const headers: Record<string, string> = {};
      const pin = getAccessPin();
      if (pin) headers["X-Access-Pin"] = pin;
      const deviceId = getDeviceId();
      if (deviceId) headers["X-Device-Id"] = deviceId;
      void fetch(`/api/chats/${encodeURIComponent(chatId)}/cancel`, {
        method: "POST",
        keepalive: true,
        headers,
      }).catch(() => undefined);
    }
    set({ generating: false, streaming: null, notice: "Генерация остановлена" });
    if (chatId && !get().incognitoActive) {
      setTimeout(() => {
        if (!get().generating) void get().openChat(chatId);
      }, 500);
    }
  },

  steerGeneration: async (text, forceAnswer = false) => {
    const instruction = (text ?? "").trim();
    if (!instruction) return;
    const chatId = get().activeId;
    if (!chatId || !get().generating) return;
    let steerRes: Awaited<ReturnType<typeof api.steerChat>>;
    try {
      // Бэкенд прерывает активный SSE-поток, сохраняет частичный <think> + Python-шаги
      // и дописывает инструкцию коррекции как пользовательское сообщение.
      // forceAnswer (чипс «⚡ Хватит думать…»): следующий запуск — без размышлений.
      steerRes = await api.steerChat(chatId, instruction, forceAnswer);
    } catch (error) {
      set({ error: `Не удалось прервать генерацию: ${errorMessage(error)}` });
      return;
    }
    // Инкогнито: чат-мет на диске некуда записать — одноразовые steer-флаги
    // уходят в следующий generate() через тело запроса (steerMeta).
    if (steerRes.ephemeral) pendingSteerMeta = steerRes.steerMeta ?? null;
    // Инвалидируем старый поток: его коллбэки больше не применяются к store.
    streamSeq += 1;
    if (activeAbort) {
      activeAbort.abort();
      activeAbort = null;
    }
    if (saveTimer) {
      clearTimeout(saveTimer);
      saveTimer = null;
    }
    set({ generating: false, streaming: null, draftText: "", error: null, notice: null });
    if (steerRes.ephemeral) {
      // Инкогнито: на диске ничего нет — бэкенд вернул материализованные
      // partialChunks из своих буферов; дописываем их к эфемерному документу
      // сами + инструкцию коррекции как steer-чанк (зеркало обычного пути).
      const partialChunks = steerRes.partialChunks ?? [];
      get().updateChat(
        (chat) => {
          if (!chat.chunkedPrompt) chat.chunkedPrompt = { chunks: [] };
          const chunks = chat.chunkedPrompt.chunks ?? [];
          chat.chunkedPrompt.chunks = [
            ...chunks,
            ...partialChunks,
            {
              role: "user",
              text: instruction,
              createTime: new Date().toISOString(),
              tokenCount: estimateTokens(instruction),
              isSteer: true,
              steerLabel: steerRes.steerLabel ?? "Коррекция курса",
              steerKind: steerRes.steerKind ?? "steer",
            },
          ];
        },
        { save: false },
      );
    } else {
      try {
        await get().openChat(chatId);
      } catch {
        // Перечитать чат не удалось — продолжаем по последним данным в store.
      }
    }
    const chunks = get().doc?.chat.chunkedPrompt?.chunks ?? [];
    const lastUser = findLastUserIndex(chunks);
    if (lastUser === null) {
      set({ notice: "Генерация прервана, но инструкция пользователя не найдена" });
      return;
    }
    await get().regenerateFrom(lastUser);
  },

  pauseForThread: async () => {
    const chatId = get().activeId;
    if (!chatId || !get().generating) return;
    const incognito = Boolean(get().incognitoActive);
    if (incognito) {
      // Инкогнито: чата на диске нет — бэкенд-пауза неприменима (load_raw
      // упал бы). Буфер стрима копим в модульной переменной: к моменту
      // отправки вопроса стрим мёртв (abort ниже + бэкенд снимает active из
      // реестра), а thinking_thread всё ещё должен получить накопленные
      // мысли/контент как partialThinking/partialContent.
      const streaming = get().streaming;
      pendingThreadPartial = {
        reasoning: streaming?.reasoning ?? "",
        content: streaming?.content ?? "",
      };
    } else {
      try {
        // Бэкенд ставит активный стрим на паузу: накопленные <think>/контент
        // сохраняются в чанк модели (карточка ответа остаётся на экране).
        await api.pauseThinkingThread(chatId);
      } catch {
        // Ошибка паузы не критична: вопрос всё равно уйдёт с partial-буфером.
      }
    }
    // Инвалидируем локальный поток: его коллбэки больше не применяются к store.
    streamSeq += 1;
    if (activeAbort) {
      activeAbort.abort();
      activeAbort = null;
    }
    if (saveTimer) {
      clearTimeout(saveTimer);
      saveTimer = null;
    }
    set({ generating: false, streaming: null, error: null, notice: null });
    if (!incognito) {
      try {
        await get().openChat(chatId);
      } catch {
        // Перечитать чат не удалось — продолжаем по последним данным в store.
      }
    }
  },

  sendThinkingThread: async (text) => {
    const question = (text ?? "").trim();
    if (!question) return;
    const chatId = get().activeId;
    if (!chatId) return;
    const wasGenerating = get().generating;
    const incognito = Boolean(get().incognitoActive);
    // Фикс гонки: если стрим ещё не успел сохраниться в JSON (или в
    // инкогнито — некуда), передаём накопленный частичный ответ: буфер
    // pauseForThread приоритетнее живого streaming (тот уже мог обнулиться).
    const streaming = get().streaming;
    const partial =
      pendingThreadPartial ?? {
        reasoning: streaming?.reasoning ?? "",
        content: streaming?.content ?? "",
      };
    pendingThreadPartial = null;
    if (incognito && wasGenerating) {
      // Инкогнито: инвалидируем локальный поток ДО запроса — бэкенд-реестр
      // активного стрима к этому моменту пуст (соединение рвётся), поэтому
      // все частичные данные несёт именно partialThinking/partialContent.
      streamSeq += 1;
      if (activeAbort) {
        activeAbort.abort();
        activeAbort = null;
      }
      if (saveTimer) {
        clearTimeout(saveTimer);
        saveTimer = null;
      }
      set({ generating: false, streaming: null, error: null, notice: null });
    }
    try {
      // Бэкенд ставит активную генерацию на паузу (частичные мысли + Python-шаги
      // сохраняются), генерирует блиц-ответ и пишет обмен в thinkingThread чанка.
      // Инкогнито: уносим полный эфемерный чат — бэкенд вернет обновлённые chunks.
      const res = await api.thinkingThread(
        chatId,
        question,
        { thinking: partial.reasoning, content: partial.content },
        incognito ? get().doc?.chat ?? null : undefined,
      );
      if (incognito && res.chunks) {
        // Заменяем чанки эфемерного документа целиком: материализованный
        // partial + тред мини-обсуждения уже внутри res.chunks.
        get().updateChat(
          (chat) => {
            if (!chat.chunkedPrompt) chat.chunkedPrompt = { chunks: [] };
            chat.chunkedPrompt.chunks = res.chunks!;
          },
          { save: false },
        );
      }
    } catch (error) {
      set({ error: `Не удалось обсудить в мыслях: ${errorMessage(error)}` });
      return;
    }
    if (wasGenerating && !incognito) {
      // Инвалидируем приостановленный поток: его коллбэки больше не применяются.
      streamSeq += 1;
      if (activeAbort) {
        activeAbort.abort();
        activeAbort = null;
      }
      if (saveTimer) {
        clearTimeout(saveTimer);
        saveTimer = null;
      }
      set({ generating: false, streaming: null, error: null, notice: null });
    }
    if (!incognito) {
      try {
        await get().openChat(chatId);
      } catch {
        // Перечитать чат не удалось — продолжаем по последним данным в store.
      }
    }
  },

  resumeThinkingThread: async () => {
    const chatId = get().activeId;
    if (!chatId || get().generating) return;
    if (get().incognitoActive) {
      // Инкогнито: клиентское зеркало бэкенд-/resume — файла чата на диске
      // нет, мутации выполняем напрямую в эфемерном документе. Итог мини-
      // обсуждения уходит user-чанком; продолжаем от него, как после steer.
      const existing = get().doc?.chat.chunkedPrompt?.chunks ?? [];
      const targetIndex = findThreadChunkIndex(existing);
      const thread = targetIndex >= 0 ? existing[targetIndex]?.thinkingThread : null;
      if (!thread?.messages?.length) {
        set({ error: "Не удалось продолжить задачу: нет мини-обсуждения для продолжения" });
        return;
      }
      const lines: string[] = [];
      for (const item of thread.messages) {
        const role = item.role === "user" ? "Пользователь" : "Модель";
        const text = String(item.text ?? "").trim();
        if (text) lines.push(`${role}: ${text}`);
      }
      const summary =
        "Продолжи основную задачу, учитывая итоги мини-обсуждения в мыслях:\n" +
        lines.join("\n");
      get().updateChat(
        (chat) => {
          // Мутация ВНУТРИ мутатора: updateChat передаёт клон чата, ссылка,
          // найденная выше, больше не указывает на живой объект.
          const now = new Date().toISOString();
          const chunks = chat.chunkedPrompt?.chunks ?? [];
          const idx = findThreadChunkIndex(chunks);
          const target = idx >= 0 ? chunks[idx] : undefined;
          if (target?.thinkingThread) {
            target.thinkingThread.resumed = true;
            target.thinkingThread.updatedAt = now;
          }
          if (!chat.chunkedPrompt) chat.chunkedPrompt = { chunks: [] };
          chat.chunkedPrompt.chunks = [
            ...chunks,
            {
              role: "user",
              text: summary,
              createTime: now,
              tokenCount: estimateTokens(summary),
              // Компактная плашка «▶ Продолжено…» (зеркало бэкенд-чанка).
              isSteer: true,
              steerLabel: "Продолжено с учётом обсуждения в мыслях",
              steerKind: "resume",
            },
          ];
        },
        { save: false },
      );
      const chunks = get().doc?.chat.chunkedPrompt?.chunks ?? [];
      const lastUser = findLastUserIndex(chunks);
      if (lastUser === null) {
        set({ notice: "Не найдено сообщение для продолжения основной задачи" });
        return;
      }
      await get().regenerateFrom(lastUser);
      return;
    }
    try {
      // Итог мини-обсуждения уходит user-чанком; продолжаем от него, как после steer.
      await api.resumeThinkingThread(chatId);
    } catch (error) {
      set({ error: `Не удалось продолжить задачу: ${errorMessage(error)}` });
      return;
    }
    try {
      await get().openChat(chatId);
    } catch {
      // Перечитать чат не удалось — продолжаем по последним данным в store.
    }
    const chunks = get().doc?.chat.chunkedPrompt?.chunks ?? [];
    const lastUser = findLastUserIndex(chunks);
    if (lastUser === null) {
      set({ notice: "Не найдено сообщение для продолжения основной задачи" });
      return;
    }
    await get().regenerateFrom(lastUser);
  },

  continueAfterAgentReport: async (reportText) => {
    const doc = get().doc;
    if (!doc) return;
    if (get().generating) {
      set({ notice: "Дождитесь завершения текущей генерации — отчёт агента будет учтён" });
      return;
    }
    const report = (reportText ?? "").trim();
    // Явная директива: агент УЖЕ завершил работу — модель подытоживает отчёт и
    // отвечает обычным текстом, НЕ делегируя задачу CLI-агенту заново (иначе
    // «Продолжить в чате» зациклило бы запуски харнеса вместо финального ответа).
    const text = report
      ? `Продолжи основную задачу с учётом отчёта CLI-агента:\n\n${report}\n\n` +
        "Кратко подытожь проделанную агентом работу и ответь пользователю обычным текстом. " +
        "НЕ вызывай CLI-агента заново (не присылай блок <harness>): отчёт выше — уже итог " +
        "завершённой работы, новых запусков агента не требуется."
      : "Продолжи основную задачу.";
    const chunks = doc.chat.chunkedPrompt?.chunks ?? [];
    const chunk: Chunk = {
      role: "user",
      text,
      createTime: new Date().toISOString(),
      tokenCount: estimateTokens(text),
      // Компактная плашка «▶ Продолжение после ответа CLI-агента» вместо
      // пузыря «Вы» (та же механика, что у resume из мыслей).
      isSteer: true,
      steerLabel: "Продолжение после ответа CLI-агента",
      steerKind: "resume",
    };
    get().updateChat(
      (chat) => {
        if (!chat.chunkedPrompt) chat.chunkedPrompt = { chunks: [] };
        chat.chunkedPrompt.chunks = [...(chat.chunkedPrompt.chunks ?? []), chunk];
      },
      { save: false },
    );
    const ok = await get().saveNow();
    if (!ok) {
      set({ error: get().error || "Не удалось сохранить отчёт агента перед продолжением" });
      return;
    }
    // Регенерация от нового user-чанка: основная модель продолжает ответ,
    // видя отчёт CLI-агента в истории сообщений.
    await get().regenerateFrom(chunks.length);
  },

  refreshActive: async () => {
    // Инкогнито: эфемерный чат не перечитывается с диска (GET дал бы 404).
    if (get().incognitoActive) return;
    const id = get().activeId;
    if (id) await get().openChat(id);
  },
}));

type StoreSetter = (
  partial: Partial<AppState> | ((state: AppState) => Partial<AppState>),
) => void;

function applyDone(event: GenerateDoneEvent, chatId: string, set: StoreSetter) {
  // Авто-название может безопасно переименовать файл на диске: бэкенд
  // возвращает новый id, и активная сессия переезжает на него без перезагрузки.
  const nextId = event.id || chatId;
  const doc: ChatDocument = {
    id: nextId,
    title: event.title,
    revision: event.revision,
    summary: event.summary,
    chat: event.chat,
    requestKeys: event.requestKeys ?? [],
  };
  set((state) => ({
    doc,
    activeId: nextId,
    chats: upsertSummary(
      nextId === chatId ? state.chats : state.chats.filter((chat) => chat.id !== chatId),
      event.summary,
    ),
    dirty: false,
    saveState: "saved",
  }));
  localStorage.setItem(LAST_CHAT_KEY, nextId);
}

/** Последний чанк-носитель thinkingThread — зеркало бэкенд-_find_thread_chunk:
 *  последний модельный чанк без isThought; если его нет — последний чанк мысли
 *  после последнего пользовательского сообщения. */
function findThreadChunkIndex(chunks: Chunk[]): number {
  for (let index = chunks.length - 1; index >= 0; index -= 1) {
    const chunk = chunks[index];
    if (chunk && chunk.role === "model" && !chunk.isThought) return index;
  }
  let lastUser = -1;
  for (let index = 0; index < chunks.length; index += 1) {
    if (chunks[index]?.role === "user") lastUser = index;
  }
  for (let index = chunks.length - 1; index > lastUser; index -= 1) {
    const chunk = chunks[index];
    if (chunk && chunk.role === "model" && chunk.isThought) return index;
  }
  return -1;
}

/** Инкогнито-аналог applyDone: эфемерного чата на диске нет — список чатов и
 *  LAST_CHAT_KEY не трогаем. Бэкенд-done эхо-возвращает id и полный in-memory
 *  чат + инлайн-снапшот инспектора; заголовок остаётся «Инкогнито-чат»,
 *  requestKeys пуст (снапшот инлайн, не файл в chat_meta). Live-трассировка
 *  берётся из живых traceSteps с пустым ключом. */
function applyDoneIncognito(
  event: GenerateDoneEvent,
  chatId: string,
  traceSteps: TraceStep[],
  set: StoreSetter,
) {
  set((state) => {
    // Защита от гонки: если инкогнито выключили/чат сменился — не применяем.
    if (!state.incognitoActive || state.doc?.id !== chatId) return {};
    return {
      doc: {
        ...state.doc,
        title: state.doc.title || "Инкогнито-чат",
        summary: event.summary ?? state.doc.summary,
        chat: event.chat ?? state.doc.chat,
        requestKeys: [],
        snapshot: event.snapshot ?? null,
        trace: traceSteps.length ? { key: "", steps: traceSteps } : state.doc.trace,
      },
    };
  });
}

export function useLocalSettings(): LocalApiSettings {
  return useAppStore(useShallow((state) => localSettingsFor(state.doc, state.settings)));
}

export function useActiveChunks(): Chunk[] {
  return useAppStore((state) => state.doc?.chat.chunkedPrompt?.chunks ?? []);
}

export function useCanRun(): boolean {
  return useAppStore((state) => {
    const chunks = state.doc?.chat.chunkedPrompt?.chunks ?? [];
    return Boolean(findLastUserIndex(chunks) !== null && !state.generating);
  });
}
