import type {
  AppSettings,
  AuthStatus,
  ChatDocument,
  ChatListResponse,
  Chunk,
  CompactionRecord,
  DeviceRecord,
  GenerateEvent,
  HarnessSettings,
  HarnessSteerEvent,
  LocalApiSettings,
  ModelInfo,
  PythonMode,
  RequestSnapshot,
  SettingsResponse,
  SystemPreset,
  TokenStats,
  UploadedAsset,
  UrlContextItem,
  WorkspaceInfo,
  YoutubeFrame,
  YoutubeMeta,
  YoutubeTranscript,
  YoutubeTranscriptMode,
  YoutubeVideo,
} from "../types";

/** Запись веб-проводника (GET /api/fs/browse). */
export interface FsEntry {
  name: string;
  path: string;
  isDir: boolean;
}

export interface FsBrowseResult {
  path: string;
  parent: string | null;
  isRoot: boolean;
  entries: FsEntry[];
}

export interface FsUploadResult {
  ok: boolean;
  dir: string;
  saved: Array<{ name: string; path: string; size: number }>;
}

/** Результат загрузки папки с устройства (POST /api/fs/upload-workspace). */
export interface RemoteWorkspaceUploadResult {
  ok: boolean;
  path: string;
  fileCount: number;
  size: number;
}

/** Результат запуска/остановки локального движка (POST /api/settings/engine/*).
 *  Требуется PIN-авторизация: гость без входа получит 401 PIN_REQUIRED. */
export interface EngineActionResult {
  ok: boolean;
  /** Имя процесса, с которым сработал бэкенд (null — processName не задан). */
  processName?: string | null;
  /** start: предыдущий процесс того же exe был остановлен перед запуском. */
  stoppedPrevious?: boolean;
  /** start: /v1/models ответил — движок готов принимать запросы. */
  ready?: boolean;
  /** start: число моделей из ответа /v1/models (если ответ распарсился). */
  modelCount?: number;
  /** stop: процесс действительно был запущен. */
  wasRunning?: boolean;
  /** stop: процесс остановлен / ресурсы (GPU, память) освобождены. */
  stopped?: boolean;
  resourcesReleased?: boolean;
  /** stop: команда остановки (stopCommand) выполнена за отведённый таймаут. */
  stopCommandDone?: boolean;
  /** stop: потребовался принудительный taskkill (процесс висел после stopCommand). */
  killed?: boolean;
}

/** Модель в едином каталоге (GET /api/settings/models/catalog): loaded=true —
 *  в памяти движка (/v1/models), false — установлена на диске (LM Studio /
 *  Basalt), но не загружена. */
export interface CatalogModel extends ModelInfo {
  loaded: boolean;
}

/** Результат единого каталога моделей (память + диск). */
export interface ModelCatalogResult {
  /** Тип движка: "lmstudio" | "basalt" | null (не определён). */
  engine: string | null;
  baseUrl: string;
  /** /v1/models ответил: false — движок выключен (тогда models без loaded). */
  engineOnline: boolean;
  /** Движок работает, даже если /v1/models пуст (модель ещё грузится в
   *  память): Strata — процесс strata-desktop.exe или порт 47831; для
   *  остальных движков равен engineOnline. По флагу разблокируется
   *  кнопка «Выгрузить». */
  engineRunning?: boolean;
  models: CatalogModel[];
  /** Сколько моделей каталога сейчас в памяти движка. */
  loadedCount: number;
  count: number;
  /** Ошибка получения дисковых моделей (null — без ошибок). */
  diskError?: string | null;
}

/** Результат ручного Load/Unload модели (POST /api/settings/models/*).
 *  Под PIN-защитой: гость без входа получит 401 PIN_REQUIRED. */
export interface ModelMemoryActionResult {
  ok: boolean;
  engine?: string;
  modelId?: string;
  /** load: модель появилась в /v1/models за отведённое время (false — таймаут). */
  loaded?: boolean;
  /** load (Basalt): предыдущий basalt.exe был добит перед запуском. */
  stoppedPrevious?: boolean;
  /** unload: модель/процесс действительно были запущены. */
  wasRunning?: boolean;
  /** unload: модель выгружена / ресурсы освобождены. */
  unloaded?: boolean;
}

const API_BASE = "/api";

// ─── PIN сетевого доступа (Tailscale / LAN) ────────────────────────────────
// PIN хранится в localStorage и передаётся заголовком X-Access-Pin во всех
// fetch-запросах; бэкенд также ставит HttpOnly cookie las_session после verify.
const PIN_STORAGE_KEY = "las_access_pin";
const DEVICE_ID_STORAGE_KEY = "las_device_id";

export function getAccessPin(): string {
  try {
    return localStorage.getItem(PIN_STORAGE_KEY) ?? "";
  } catch {
    return "";
  }
}

export function setAccessPin(pin: string): void {
  try {
    if (pin) localStorage.setItem(PIN_STORAGE_KEY, pin);
    else localStorage.removeItem(PIN_STORAGE_KEY);
  } catch {
    /* localStorage недоступен — PIN не сохранится */
  }
}

/** Стабильный id устройства (localStorage): бэкенд ведёт по нему журнал
 *  доверенных устройств и мгновенный сброс сессий при смене PIN. */
export function getDeviceId(): string {
  try {
    let id = localStorage.getItem(DEVICE_ID_STORAGE_KEY) ?? "";
    if (!id) {
      id =
        typeof crypto !== "undefined" && "randomUUID" in crypto
          ? crypto.randomUUID()
          : `dev-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
      localStorage.setItem(DEVICE_ID_STORAGE_KEY, id);
    }
    return id;
  } catch {
    return "";
  }
}

export class ApiError extends Error {
  status: number;

  constructor(message: string, status = 0) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

/**
 * FastAPI может вернуть `detail` строкой, объектом ({"message": ...}) или
 * массивом ошибок валидации 422 ([{"loc": [...], "msg": ...}]).
 * Превращаем любой вариант в человекочитаемый текст, без "[object Object]".
 */
export function formatErrorDetail(detail: unknown): string {
  if (detail === null || detail === undefined) return "";
  if (typeof detail === "string") return detail;
  if (typeof detail !== "object") return String(detail);
  if (Array.isArray(detail)) {
    const parts = detail
      .map((item) => {
        if (typeof item === "string") return item;
        if (item && typeof item === "object") {
          const record = item as Record<string, unknown>;
          const message =
            typeof record.msg === "string"
              ? record.msg
              : typeof record.message === "string"
                ? record.message
                : "";
          if (!message) return "";
          const location = Array.isArray(record.loc)
            ? record.loc.filter((part) => part !== "body").join(".")
            : "";
          return location ? `${location}: ${message}` : message;
        }
        return "";
      })
      .filter(Boolean);
    return parts.length ? parts.join("; ") : safeStringify(detail);
  }
  const record = detail as Record<string, unknown>;
  for (const key of ["message", "error", "detail"]) {
    const value = record[key];
    if (typeof value === "string" && value.trim()) return value;
  }
  return safeStringify(detail);
}

/** Извлекает читаемое сообщение из ошибки любой формы (Error, Response-JSON, строка). */
export function extractErrorMessage(error: unknown): string {
  if (error instanceof ApiError || error instanceof Error) return error.message;
  if (typeof error === "string") return error;
  if (error && typeof error === "object") {
    const record = error as Record<string, unknown>;
    if ("detail" in record) {
      const detail = formatErrorDetail(record.detail);
      if (detail) return detail;
    }
    if (typeof record.message === "string" && record.message.trim()) return record.message;
    return safeStringify(error);
  }
  return String(error);
}

function safeStringify(value: unknown): string {
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  let response: Response;
  try {
    response = await fetch(`${API_BASE}${path}`, {
      ...init,
      headers: requestHeaders(init),
    });
  } catch (error) {
    throw new ApiError(
      error instanceof Error ? error.message : "Не удалось связаться с backend",
    );
  }
  const text = await response.text();
  let payload: unknown = null;
  if (text) {
    try {
      payload = JSON.parse(text);
    } catch {
      payload = text;
    }
  }
  if (!response.ok) {
    let detail = "";
    if (payload && typeof payload === "object" && "detail" in payload) {
      detail = formatErrorDetail((payload as { detail?: unknown }).detail);
    } else if (typeof payload === "string") {
      detail = payload;
    }
    throw new ApiError(detail || `HTTP ${response.status}`, response.status);
  }
  return payload as T;
}

/**
 * Заголовок Content-Type важен: для FormData его выставить нельзя, иначе
 * браузер не добавит multipart boundary, и FastAPI вернёт 422
 * «Field required» вместо загрузки файла.
 */
function requestHeaders(init?: RequestInit): Record<string, string> {
  const headers: Record<string, string> = { ...(init?.headers as Record<string, string> | undefined) };
  const hasContentType = Object.keys(headers).some((key) => key.toLowerCase() === "content-type");
  if (init?.body && !(init.body instanceof FormData) && !hasContentType) {
    headers["Content-Type"] = "application/json";
  }
  const pin = getAccessPin();
  if (pin) headers["X-Access-Pin"] = pin;
  const deviceId = getDeviceId();
  if (deviceId) headers["X-Device-Id"] = deviceId;
  return headers;
}

export const api = {
  // ─── Сетевой доступ / PIN (Tailscale / LAN) ──────────────────────────────
  getAuthStatus(): Promise<AuthStatus> {
    return request<AuthStatus>(`/auth/status`);
  },

  verifyPin(pin: string): Promise<{ ok: boolean; pinEpoch?: number }> {
    return request<{ ok: boolean; pinEpoch?: number }>(`/auth/verify`, {
      method: "POST",
      body: JSON.stringify({ pin, deviceId: getDeviceId() }),
    });
  },

  saveNetworkSettings(payload: {
    networkAccessEnabled?: boolean;
    networkPin?: string;
    clearPin?: boolean;
  }): Promise<{ ok: boolean; networkAccessEnabled: boolean; hasPin: boolean; pinEpoch?: number }> {
    return request(`/auth/pin`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },

  // ─── Доверенные устройства (смена PIN + сброс сессий через pinEpoch) ──────
  listDevices(): Promise<{ devices: DeviceRecord[]; trustedDeviceIds: string[] }> {
    return request(`/auth/devices`);
  },

  trustDevice(deviceId: string, trusted = true): Promise<{ ok: boolean; deviceId: string; trusted: boolean }> {
    return request(`/auth/devices/trust`, {
      method: "POST",
      body: JSON.stringify({ deviceId, trusted }),
    });
  },

  deleteDevice(deviceId: string): Promise<{ ok: boolean; deviceId: string }> {
    return request(`/auth/devices/${encodeURIComponent(deviceId)}`, {
      method: "DELETE",
    });
  },

  // ─── CLI-агент (Харнес): настройки строго для локального ПК / доверенного ──
  // Бэкенд отдаёт их отдельным /api/settings/harness (403 TRUSTED_ONLY гостю);
  // в общем GET /api/settings этих ключей намеренно нет.
  getHarnessSettings(): Promise<HarnessSettings> {
    return request(`/settings/harness`);
  },

  saveHarnessSettings(
    payload: Partial<HarnessSettings>,
  ): Promise<HarnessSettings> {
    return request(`/settings/harness`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },

  // ─── Удалённое управление локальным движком (старт/стоп процессов) ────────
  // Пресеты движков живут во фронтенде (localStorage); бэкенд получает
  // startCommand/stopCommand/processName/baseUrl в теле запроса. Оба
  // эндпоинта под PIN-защитой: 401 PIN_REQUIRED без входа.

  /** Запускает движок: сначала мягко останавливает предыдущее (stopCommand,
   *  затем taskkill по processName, если процесс ещё висит), затем стартует
   *  startCommand в новом окне консоли — живые логи (tok/s, прогресс загрузки)
   *  пишутся прямо в это окно; процесс переживает перезапуск сервера — и ждёт
   *  готовности /v1/models до 25 секунд. */
  startEngine(payload: {
    baseUrl: string;
    startCommand: string;
    stopCommand?: string;
    processName?: string;
    /** Подсказка типа движка ("lmstudio" | "basalt"): для LM Studio/Bionic
     *  предзапуск использует расширенный stop (lms unload/server stop +
     *  taskkill всех процессов семейства). */
    engine?: string;
  }): Promise<EngineActionResult> {
    return request(`/settings/engine/start`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },

  /** Останавливает движок гибко: если задан stopCommand (например, LM Studio:
   *  «lms unload --all») — сначала выполняет его (таймаут 10 с), затем если
   *  processName задан и процесс всё ещё висит, добивает его taskkill
   *  /F /T /IM + проверка по tasklist, что процесс реально исчез (статус
   *  освобождения ресурсов). Для семейства LM Studio/Bionic (engine-подсказка,
   *  baseUrl с портом 1234 или processName из семейства): lms unload --all +
   *  lms server stop (полный путь к lms.exe), затем taskkill для ВСЕХ
   *  «LM Studio.exe», «bionic.exe», «lms.exe». */
  stopEngine(payload: {
    processName?: string;
    stopCommand?: string;
    baseUrl?: string;
    engine?: string;
  }): Promise<EngineActionResult> {
    return request(`/settings/engine/stop`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },

  // ─── Единый каталог моделей и ручной Load/Unload в памяти ─────────────────
  // catalog — read-only (без PIN, как /api/llm/models); load/unload — под
  // PIN-защитой (_require_engine_auth): 401 PIN_REQUIRED без входа.

  /** Единый каталог чат-моделей: загруженные в память движка + установленные
   *  на диске (LM Studio через lms ls, Basalt через папку C:\Tools\Basalt).
   *  Не-чат модели (эмбеддинги, whisper, tts, rerank, mmproj) исключаются
   *  бэкендом из обоих источников. */
  getModelCatalog(baseUrl: string, engine?: string): Promise<ModelCatalogResult> {
    const params = new URLSearchParams({ baseUrl });
    if (engine) params.set("engine", engine);
    return request(`/settings/models/catalog?${params.toString()}`);
  },

  /** Ручная загрузка модели в память движка. LM Studio: проверка сервера +
   *  lms unload --all + lms load <id> --yes, ожидание модели в /v1/models;
   *  Basalt: добитие старого basalt.exe, запуск лаунчера (uncensored/Abliterated
   *  → start_basalt_uncensored.bat, иначе start_basalt.bat), ожидание до 240 с
   *  (34-гиговую модель грузит несколько минут). */
  loadModelIntoMemory(payload: {
    modelId: string;
    baseUrl: string;
    engine?: string;
  }): Promise<ModelMemoryActionResult> {
    return request(`/settings/models/load`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },

  /** Ручная выгрузка моделей из памяти движка. LM Studio: lms unload --all
   *  (GUI остаётся открытым); Basalt: остановка basalt.exe. */
  unloadModelFromMemory(payload: {
    baseUrl: string;
    engine?: string;
  }): Promise<ModelMemoryActionResult> {
    return request(`/settings/models/unload`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },

  /** Синхронизация активного провайдера/URL и модели в opencode.json проекта
   *  и глобальный конфиг opencode (только локальный ПК / доверенное устройство).
   *  setDefaultModel=true — менять ещё и корневой "model" («Сделать моделью
   *  по умолчанию»); иначе модель только добавляется в provider.<id>.models. */
  syncOpenCode(payload: {
    baseUrl: string;
    apiKey?: string;
    model: string;
    providerId?: string;
    providerName?: string;
    setDefaultModel?: boolean;
  }): Promise<{
    ok: boolean;
    patched: Array<{
      path: string;
      provider: string;
      model: string;
      created: boolean;
      modelAdded?: boolean;
      defaultModelChanged?: boolean;
    }>;
    skipped: string[];
  }> {
    return request(`/system/opencode-sync`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },

  // ─── Веб-проводник по папкам ПК и загрузка файлов с устройства ────────────
  browseFs(path?: string | null): Promise<FsBrowseResult> {
    const params = new URLSearchParams();
    if (path) params.set("path", path);
    return request(`/fs/browse?${params.toString()}`);
  },

  mkdirFs(path: string, name: string): Promise<{ ok: boolean; path: string; name: string }> {
    return request(`/fs/mkdir`, {
      method: "POST",
      body: JSON.stringify({ path, name }),
    });
  },

  uploadFsFiles(files: File[], dir?: string | null): Promise<FsUploadResult> {
    const form = new FormData();
    for (const file of files) form.append("files", file);
    const params = new URLSearchParams();
    if (dir) params.set("dir", dir);
    return request(`/fs/upload?${params.toString()}`, {
      method: "POST",
      body: form,
      headers: {},
    });
  },

  /** Загрузка папки с устройства: файлы + относительные пути → изолированная
   *  рабочая папка чата (data/remote_workspaces/...). */
  uploadWorkspace(
    chatId: string,
    name: string,
    files: File[],
    relativePaths: string[],
  ): Promise<RemoteWorkspaceUploadResult> {
    const form = new FormData();
    form.append("chatId", chatId);
    form.append("name", name);
    for (const file of files) form.append("files", file);
    for (const rel of relativePaths) form.append("relativePaths", rel);
    return request(`/fs/upload-workspace`, {
      method: "POST",
      body: form,
      headers: {},
    });
  },

  /** Скачивание рабочей папки чата ZIP-архивом (имя файла из Content-Disposition). */
  async downloadWorkspace(chatId: string): Promise<void> {
    const response = await fetch(
      `${API_BASE}/fs/download-workspace?chatId=${encodeURIComponent(chatId)}`,
      { headers: requestHeaders() },
    );
    if (!response.ok) {
      let detail = `HTTP ${response.status}`;
      try {
        const parsed = await response.json();
        detail = formatErrorDetail(parsed?.detail ?? parsed) || detail;
      } catch {
        /* тело не JSON — оставляем HTTP-код */
      }
      throw new ApiError(detail, response.status);
    }
    const blob = await response.blob();
    const disposition = response.headers.get("Content-Disposition") ?? "";
    const match = disposition.match(/filename="?([^"]+)"?/i);
    const filename = match?.[1] ?? `workspace-${chatId}.zip`;
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = filename;
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    URL.revokeObjectURL(url);
  },

  /** Очистка временных удалённых рабочих папок (только локальный ПК / доверенный). */
  deleteRemoteWorkspaces(): Promise<{ ok: boolean; removed: number }> {
    return request(`/fs/remote-workspaces`, { method: "DELETE" });
  },

  listChats(query = "", refresh = false): Promise<ChatListResponse> {
    const params = new URLSearchParams();
    if (query) params.set("q", query);
    if (refresh) params.set("refresh", "true");
    return request<ChatListResponse>(`/chats?${params.toString()}`);
  },

  getChat(id: string): Promise<ChatDocument> {
    return request<ChatDocument>(`/chats/${encodeURIComponent(id)}`);
  },

  createChat(title: string, autoTitle = false): Promise<ChatDocument> {
    return request<ChatDocument>(`/chats`, {
      method: "POST",
      body: JSON.stringify({ title, autoTitle }),
    });
  },

  saveChat(id: string, chat: ChatDocument["chat"]): Promise<ChatDocument> {
    return request<ChatDocument>(`/chats/${encodeURIComponent(id)}`, {
      method: "PUT",
      body: JSON.stringify({ chat }),
    });
  },

  renameChat(id: string, title: string): Promise<ChatDocument> {
    return request<ChatDocument>(`/chats/${encodeURIComponent(id)}`, {
      method: "PATCH",
      body: JSON.stringify({ title }),
    });
  },

  /** Мягкое прерывание генерации: сохранить частичный результат + инструкция коррекции.
   *  Инкогнито (ephemeral): на диск ничего не пишется — бэкенд возвращает
   *  материализованные partialChunks из серверных буферов + одноразовые
   *  steerMeta-флаги для следующего generate(). */
  steerChat(
    id: string,
    text: string,
    forceAnswer = false,
  ): Promise<{
    ok: boolean;
    id: string;
    title: string;
    revision: string;
    ephemeral?: boolean;
    steerLabel?: string;
    steerKind?: string;
    steerMeta?: Record<string, unknown> | null;
    partialChunks?: Chunk[];
  }> {
    return request(`/chats/${encodeURIComponent(id)}/steer`, {
      method: "POST",
      body: JSON.stringify({ text, forceAnswer }),
    });
  },

  /** Этап 2: мини-обсуждение в мыслях (Thinking Thread) — блиц-ответ модели.
   *  partial: накопленный частичный ответ стрима (фикс гонки — если бэкенд
   *  ещё не успел сохранить его в JSON чата, он материализует буфер сам).
   *  chat: инкогнито — полный эфемерный документ (бэкенд не читает/не пишет
   *  диск и возвращает обновлённый массив chunks). */
  thinkingThread(
    id: string,
    text: string,
    partial?: { thinking?: string; content?: string },
    chat?: ChatDocument["chat"] | null,
  ): Promise<{
    ok: boolean;
    id: string;
    revision: string;
    thread: import("../types").ThinkingThread;
    chunks?: Chunk[];
  }> {
    return request(`/chats/${encodeURIComponent(id)}/thinking-thread`, {
      method: "POST",
      body: JSON.stringify({
        text,
        partialThinking: partial?.thinking ?? "",
        partialContent: partial?.content ?? "",
        ...(chat ? { chat } : {}),
      }),
    });
  },

  /** Мягкая пауза генерации при включении режима «Обсудить в мыслях»:
   *  бэкенд сохраняет накопленные мысли/контент в чанк модели, поток замирает. */
  pauseThinkingThread(id: string): Promise<{ ok: boolean; paused: boolean }> {
    return request(`/chats/${encodeURIComponent(id)}/thinking-thread/pause`, {
      method: "POST",
    });
  },

  /** Этап 2: «▶ Продолжить основную задачу» — итог обсуждения уходит user-чанком. */
  resumeThinkingThread(
    id: string,
  ): Promise<{ ok: boolean; id: string; revision: string; startIndex: number }> {
    return request(`/chats/${encodeURIComponent(id)}/thinking-thread/resume`, {
      method: "POST",
    });
  },

  /** Шаг 4: «💾 Сохранить в чаты» — запись эфемерного инкогнито-чата в основную
   *  БД одним запросом (сообщения, thinking, источники/медиа, снапшот инспектора,
   *  мета рабочей папки). Возвращает сохранённый документ обычного чата. */
  persistTemporaryChat(
    chatId: string,
    chat: ChatDocument["chat"],
    title?: string,
    snapshot?: import("../types").RequestSnapshot | null,
  ): Promise<ChatDocument> {
    return request<ChatDocument>(`/chats/persist`, {
      method: "POST",
      body: JSON.stringify({ chatId, chat, title: title ?? null, snapshot: snapshot ?? null }),
    });
  },

  // Память чата (компактинг): summary + договорённости + стиль, закреплённые сообщения
  getCompaction(id: string): Promise<{ compaction: CompactionRecord }> {
    return request<{ compaction: CompactionRecord }>(
      `/chats/${encodeURIComponent(id)}/compaction`,
    );
  },

  saveCompaction(
    id: string,
    payload: { summary: string; agreements: string[]; styleAndRules: string },
  ): Promise<{ compaction: CompactionRecord }> {
    return request<{ compaction: CompactionRecord }>(
      `/chats/${encodeURIComponent(id)}/compaction`,
      { method: "PUT", body: JSON.stringify(payload) },
    );
  },

  deleteCompaction(id: string): Promise<{ ok: boolean; deleted: boolean }> {
    return request<{ ok: boolean; deleted: boolean }>(
      `/chats/${encodeURIComponent(id)}/compaction`,
      { method: "DELETE" },
    );
  },

  compactChat(id: string): Promise<{ compaction: CompactionRecord }> {
    return request<{ compaction: CompactionRecord }>(
      `/chats/${encodeURIComponent(id)}/compact`,
      { method: "POST" },
    );
  },

  pinMessage(id: string, index: number): Promise<{ pinnedIndices: number[] }> {
    return request<{ pinnedIndices: number[] }>(`/chats/${encodeURIComponent(id)}/pin`, {
      method: "POST",
      body: JSON.stringify({ index }),
    });
  },

  // ─── Глобальная база памяти чатов (RAG, Шаг 6.4) ─────────────────────────
  // GET /api/memory/status — счётчики базы и чёрный список;
  // POST /reindex — инкрементальная индексация; POST /exclude — чат вне базы;
  // POST /mark — метка качества ответа ✅/❌/neutral.

  getMemoryStatus(): Promise<MemoryStatus> {
    return request<MemoryStatus>(`/memory/status`);
  },

  reindexMemory(): Promise<MemoryReindexResult> {
    return request<MemoryReindexResult>(`/memory/reindex`, { method: "POST" });
  },

  setMemoryExcluded(chatId: string, excluded: boolean): Promise<MemoryExcludeResult> {
    return request<MemoryExcludeResult>(`/memory/exclude`, {
      method: "POST",
      body: JSON.stringify({ chat_id: chatId, excluded }),
    });
  },

  markMemoryFrame(
    chatId: string,
    frameIndex: number,
    status: FrameMarkStatus,
  ): Promise<{ ok: boolean; chatId: string; frameIndex: number; status: FrameMarkStatus }> {
    return request(`/memory/mark`, {
      method: "POST",
      body: JSON.stringify({ chat_id: chatId, frame_index: frameIndex, status }),
    });
  },

  getSettings(): Promise<SettingsResponse> {
    return request<SettingsResponse>(`/settings`);
  },

  updateSettings(
    payload: Partial<AppSettings> & {
      clearApiKey?: boolean;
      clearBraveApiKey?: boolean;
      clearTavilyApiKey?: boolean;
    },
  ): Promise<SettingsResponse> {
    return request<SettingsResponse>(`/settings`, {
      method: "PUT",
      body: JSON.stringify(payload),
    });
  },

  /** «Вайб-шопинг»: видимое окно Chromium с постоянным профилем (капча,
   *  город/ПВЗ, аккаунты). Повторный вызов при открытом окне — alreadyOpen. */
  openBrowserProfile(): Promise<{ ok: boolean; pid?: number; alreadyOpen?: boolean }> {
    return request(`/search/open-browser-profile`, { method: "POST" });
  },

  selectChatDir(): Promise<{
    ok: boolean;
    cancelled?: boolean;
    chatDir: string;
    chatDirExists?: boolean;
  }> {
    return request(`/system/select-chat-dir`, { method: "POST" });
  },

  // ----- Рабочая папка ПК для Python-инструмента (Шаг 8.1) -----
  pickWorkspaceFolder(): Promise<{
    ok: boolean;
    cancelled?: boolean;
    folder: string;
    exists?: boolean;
    error?: string;
  }> {
    return request(`/system/pick-folder`, { method: "POST" });
  },

  getChatWorkspace(chatId: string): Promise<WorkspaceInfo | null> {
    return request<WorkspaceInfo | null>(`/chats/${encodeURIComponent(chatId)}/workspace`);
  },

  setChatWorkspace(chatId: string, dir: string): Promise<WorkspaceInfo> {
    return request<WorkspaceInfo>(`/chats/${encodeURIComponent(chatId)}/workspace`, {
      method: "POST",
      body: JSON.stringify({ dir }),
    });
  },

  clearChatWorkspace(chatId: string): Promise<{ ok: boolean }> {
    return request<{ ok: boolean }>(`/chats/${encodeURIComponent(chatId)}/workspace`, {
      method: "DELETE",
    });
  },

  restoreChatWorkspaceBackup(chatId: string): Promise<{
    ok: boolean;
    restored: number;
    backup?: string;
    error?: string;
  }> {
    return request(`/chats/${encodeURIComponent(chatId)}/workspace/restore`, { method: "POST" });
  },

  getSystemPresets(): Promise<{ presets: SystemPreset[] }> {
    return request<{ presets: SystemPreset[] }>(`/system/presets`);
  },

  saveSystemPreset(payload: {
    id?: string | null;
    title: string;
    text: string;
  }): Promise<{ preset: SystemPreset; presets: SystemPreset[] }> {
    return request<{ preset: SystemPreset; presets: SystemPreset[] }>(`/system/presets`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },

  deleteSystemPreset(presetId: string): Promise<{ ok: boolean; presets: SystemPreset[] }> {
    return request<{ ok: boolean; presets: SystemPreset[] }>(
      `/system/presets/${encodeURIComponent(presetId)}`,
      { method: "DELETE" },
    );
  },

  importSystemPresetsFromChats(): Promise<{
    ok: boolean;
    added: number;
    presets: SystemPreset[];
    chatDir: string;
  }> {
    return request(`/system/presets/import-from-chats`, { method: "POST" });
  },

  getModels(baseUrl: string, apiKey?: string): Promise<{ models: ModelInfo[]; baseUrl: string }> {
    const params = new URLSearchParams({ baseUrl });
    if (apiKey) params.set("apiKey", apiKey);
    return request<{ models: ModelInfo[]; baseUrl: string; count: number }>(
      `/llm/models?${params.toString()}`,
    );
  },

  countTokens(payload: {
    texts: string[];
    system: string;
    imageCount: number;
    fileCount: number;
    thoughtTexts: string[];
    chatId?: string | null;
    urlContext?: boolean;
  }): Promise<TokenStats> {
    return request<TokenStats>(`/tokens/count`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },

  getUrlContext(chatId: string): Promise<{ items: UrlContextItem[] }> {
    return request<{ items: UrlContextItem[] }>(
      `/chats/${encodeURIComponent(chatId)}/url-context`,
    );
  },

  setUrlExcluded(chatId: string, urlId: string, excluded: boolean): Promise<{ ok: boolean }> {
    return request<{ ok: boolean }>(`/chats/${encodeURIComponent(chatId)}/url-context`, {
      method: "PUT",
      body: JSON.stringify({ urlId, excluded }),
    });
  },

  getRequestSnapshot(chatId: string, key: string): Promise<RequestSnapshot> {
    const params = new URLSearchParams({ key });
    return request<RequestSnapshot>(
      `/chats/${encodeURIComponent(chatId)}/request-snapshot?${params.toString()}`,
    );
  },

  extractUrl(
    url: string,
    force = false,
  ): Promise<{
    ok: boolean;
    error?: string;
    record?: {
      url: string;
      urlId: string;
      title: string;
      domain: string;
      textLength: number;
      truncated?: boolean;
    } | null;
  }> {
    return request(`/assets/extract-url`, {
      method: "POST",
      body: JSON.stringify({ url, force }),
    });
  },

  // ─── YouTube/Shorts (этап 4) ─────────────────────────────────────────────
  // POST /youtube/parse — единственный сетевой вход; GET-эндпоинты читают
  // только локальный кэш data/youtube_cache/ (404 = видео не разобрано).

  parseYoutube(
    url: string,
    mode: YoutubeTranscriptMode = "auto",
    forceRefresh = false,
    startSec: number | null = null,
    endSec: number | null = null,
  ): Promise<{ ok: boolean; videoId: string; meta: YoutubeMeta; transcript: YoutubeTranscript }> {
    return request(`/youtube/parse`, {
      method: "POST",
      body: JSON.stringify({
        url,
        mode,
        forceRefresh,
        start_sec: startSec,
        end_sec: endSec,
      }),
    });
  },

  getYoutubeVideo(videoId: string): Promise<YoutubeVideo> {
    return request<YoutubeVideo>(`/youtube/${encodeURIComponent(videoId)}`);
  },

  extractYoutubeFrames(
    videoId: string,
    maxFrames = 10,
    minIntervalSec = 4,
    startSec: number | null = null,
    endSec: number | null = null,
  ): Promise<{ ok: boolean; videoId: string; frames: YoutubeFrame[]; tokenCount: number | null }> {
    return request(`/youtube/${encodeURIComponent(videoId)}/extract-frames`, {
      method: "POST",
      body: JSON.stringify({
        max_frames: maxFrames,
        min_interval_sec: minIntervalSec,
        start_sec: startSec,
        end_sec: endSec,
      }),
    });
  },

  captureYoutubeFrame(
    videoId: string,
    timestampSec: number,
  ): Promise<{ ok: boolean; videoId: string; frame: YoutubeFrame; frames: YoutubeFrame[]; tokenCount: number | null }> {
    return request(`/youtube/${encodeURIComponent(videoId)}/capture-frame`, {
      method: "POST",
      body: JSON.stringify({ timestamp_sec: timestampSec }),
    });
  },

  uploadYoutubeFrame(
    videoId: string,
    file: File,
    timestampSec: number,
  ): Promise<{ ok: boolean; videoId: string; frame: YoutubeFrame; frames: YoutubeFrame[]; tokenCount: number | null }> {
    const form = new FormData();
    form.append("file", file);
    form.append("timestamp_sec", String(timestampSec));
    return request(`/youtube/${encodeURIComponent(videoId)}/upload-frame`, {
      method: "POST",
      body: form,
      headers: {},
    });
  },

  deleteYoutubeFrame(
    videoId: string,
    frameId: string,
  ): Promise<{ ok: boolean; videoId: string; deletedFrameId: string; frames: YoutubeFrame[]; tokenCount: number | null }> {
    return request(`/youtube/${encodeURIComponent(videoId)}/frames/${encodeURIComponent(frameId)}`, {
      method: "DELETE",
    });
  },

  uploadAsset(file: File): Promise<UploadedAsset> {
    const form = new FormData();
    form.append("file", file);
    return request<UploadedAsset>(`/assets/upload`, {
      method: "POST",
      body: form,
      headers: {},
    });
  },

  listLocalAssets(
    query: string,
    kind: "image" | "document" | "video" | "all",
    offset = 0,
    limit = 120,
  ): Promise<{
    items: LocalAssetItem[];
    total: number;
    offset: number;
    limit: number;
    folder: string;
  }> {
    const params = new URLSearchParams({ q: query, kind, offset: String(offset), limit: String(limit) });
    return request(`/assets/local?${params.toString()}`);
  },

  deleteChat(id: string): Promise<{ ok: boolean }> {
    return request<{ ok: boolean }>(`/chats/${encodeURIComponent(id)}`, {
      method: "DELETE",
    });
  },

  // ─── Корзина удалённых чатов (data/trash) ─────────────────────────────────
  listTrash(): Promise<TrashListResponse> {
    return request<TrashListResponse>(`/trash`);
  },

  restoreTrashItem(filename: string): Promise<{ ok: boolean; filename: string; title: string }> {
    return request(`/trash/${encodeURIComponent(filename)}/restore`, { method: "POST" });
  },

  deleteTrashItem(filename: string): Promise<{ ok: boolean; deleted: string }> {
    return request(`/trash/${encodeURIComponent(filename)}`, { method: "DELETE" });
  },

  emptyTrash(): Promise<{ ok: boolean; removed: number }> {
    return request(`/trash`, { method: "DELETE" });
  },

  // ─── Голосовой ввод (VoiceInput) ──────────────────────────────────────────
  // Системная push-to-talk утилита (~/Documents/VoiceInput): LAS только
  // запускает её в свёрнутом окне и забирает диктовку из буфера обмена
  // Windows (pyperclip.copy + Ctrl+V) — файлы VoiceInput не изменяются.

  voiceStatus(): Promise<{ running: boolean }> {
    return request(`/voice/status`);
  },

  voiceEnsure(): Promise<{ running: boolean; justStarted: boolean }> {
    return request(`/voice/ensure`, { method: "POST" });
  },

  voiceClipboard(): Promise<{ text: string }> {
    return request(`/voice/clipboard`);
  },
};

export interface TrashItem {
  filename: string;
  title: string;
  deletedAt: string;
  messageCount: number | null;
  size: number;
}

export interface TrashListResponse {
  items: TrashItem[];
  count: number;
  trashDir: string;
}

export interface LocalAssetItem {
  name: string;
  kind: "image" | "video" | "document";
  mimeType: string;
  size: number;
  sizeLabel: string;
  mtime: string;
  fileUrl: string;
  thumbUrl: string | null;
  isText: boolean;
}

/** Метка качества ответа в базе памяти: ✅ рабочее решение / ❌ неудачная попытка. */
export type FrameMarkStatus = "neutral" | "verified" | "failed";

export interface MemoryStatus {
  indexedChats: number;
  totalChunks: number;
  embeddedChunks: number;
  verifiedChunks: number;
  failedChunks: number;
  excludedChatIds: string[];
  embeddingModel: string;
  rerankerModel: string;
  dbPath: string;
}

export interface MemoryReindexResult {
  indexedChats: number;
  skippedChats: number;
  removedChats: number;
  indexedChunks: number;
  failedChats: string[];
  autoExcludedChats: string[];
  embeddingModel: string;
  tookMs: number;
}

export interface MemoryExcludeResult {
  ok: boolean;
  chatId: string;
  excluded: boolean;
  excludedChatIds: string[];
}

export interface StreamCallbacks {
  onEvent: (event: GenerateEvent) => void;
}

export async function streamGenerate(
  chatId: string,
  payload: {
    startIndex: number | null;
    settings: LocalApiSettings;
    /** Шаг 6.4: одноразовый глобальный RAG-поиск по памяти других чатов. */
    useGlobalMemory?: boolean;
    /** Шаг 7.2: режим Python-песочницы (auto|always|off), эфемерный, вне runSettings. */
    pythonMode?: PythonMode;
    /** CLI-агент (Харнес): флаг «Авто/Выкл» из Composer, эфемерный. */
    harnessEnabled?: boolean;
    /** Шаг 4: режим «Инкогнито» — временный чат только в памяти вкладки. */
    incognito?: boolean;
    /** Инкогнито: полный эфемерный документ чата (вместо чтения с диска). */
    chat?: ChatDocument["chat"] | null;
    /** Инкогнито: одноразовые steer-флаги из ответа /steer для этого запуска. */
    steerMeta?: Record<string, unknown> | null;
  },
  callbacks: StreamCallbacks,
  signal?: AbortSignal,
): Promise<void> {
  let response: Response;
  try {
    const streamHeaders: Record<string, string> = {
      "Content-Type": "application/json",
      Accept: "text/event-stream",
    };
    const streamPin = getAccessPin();
    if (streamPin) streamHeaders["X-Access-Pin"] = streamPin;
    response = await fetch(`${API_BASE}/chats/${encodeURIComponent(chatId)}/generate`, {
      method: "POST",
      headers: streamHeaders,
      body: JSON.stringify(payload),
      signal,
    });
  } catch (error) {
    if ((error as DOMException)?.name === "AbortError") throw error;
    throw new ApiError("Не удалось запустить генерацию. Backend недоступен.");
  }
  if (!response.ok) {
    const text = await response.text();
    let detail = `HTTP ${response.status}`;
    try {
      const parsed = JSON.parse(text);
      detail =
        formatErrorDetail(parsed && typeof parsed === "object" ? parsed.detail ?? parsed : parsed) ||
        detail;
    } catch {
      if (text) detail = text.slice(0, 500);
    }
    throw new ApiError(detail, response.status);
  }
  if (!response.body) {
    throw new ApiError("Браузер не поддерживает потоковый ответ");
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let finished = false;

  const processBlock = (block: string) => {
    if (!block.trim()) return;
    const dataLines: string[] = [];
    for (const line of block.split(/\r?\n/)) {
      if (line.startsWith("data:")) dataLines.push(line.slice(5).trimStart());
    }
    if (!dataLines.length) return;
    const raw = dataLines.join("\n");
    if (!raw || raw === "[DONE]") return;
    let event: GenerateEvent;
    try {
      event = JSON.parse(raw) as GenerateEvent;
    } catch {
      return;
    }
    callbacks.onEvent(event);
    if (event.type === "done" || event.type === "error" || event.type === "steered") finished = true;
  };

  try {
    while (!finished) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let match: RegExpExecArray | null;
      const separator = /\r?\n\r?\n/g;
      let consumed = 0;
      while ((match = separator.exec(buffer)) !== null) {
        processBlock(buffer.slice(consumed, match.index));
        consumed = match.index + match[0].length;
      }
      if (consumed > 0) buffer = buffer.slice(consumed);
    }
    buffer += decoder.decode();
    if (!finished && buffer.trim()) processBlock(buffer);
  } finally {
    reader.releaseLock();
  }
}

/** Результат «⏸ Пауза» (POST /chats/{id}/harness-pause). */
export interface HarnessPauseResult {
  ok: boolean;
  /** Дерево процессов агента действительно убито. */
  killed: boolean;
  /** Активный session_id opencode (для продолжения через «Спросить»). */
  sessionId: string | null;
}

/**
 * «⏸ Пауза» в панели «Вклиниться в агента»: мгновенно останавливает процесс
 * CLI-агента и основную генерацию (GPU освобождается), но session_id остаётся
 * активным — панель не закрывается, пользователь спокойно формулирует вопрос
 * и жмёт «Спросить», продолжив ту же сессию opencode.
 */
export async function pauseHarness(chatId: string): Promise<HarnessPauseResult> {
  return request<HarnessPauseResult>(`/chats/${encodeURIComponent(chatId)}/harness-pause`, {
    method: "POST",
  });
}

/** Результат «■ Завершить» (POST /chats/{id}/cancel). */
export interface HarnessStopResult {
  ok: boolean;
  /** Была активная генерация (после паузы её уже нет — только окно). */
  active: boolean;
  /** Дерево процессов агента/steering убито. */
  killed: boolean;
  /** Окно живого лога закрыто STOP-маркером. */
  windowClosed?: boolean;
}

/**
 * «■ Завершить» в панели паузы: закрывает окно живого лога CLI-агента
 * (STOP-маркер — окно закрывается сразу, без Read-Host) и добивает дерево
 * процессов steering-запуска, если оно ещё работает. Работает и после
 * завершения генерации (панель «Спросить» остаётся открыта в паузе).
 */
export async function stopHarness(chatId: string): Promise<HarnessStopResult> {
  return request<HarnessStopResult>(`/chats/${encodeURIComponent(chatId)}/cancel`, {
    method: "POST",
  });
}

/**
 * «Вклиниться в агента» (Harness Steering): вопрос в текущую сессию opencode.
 * SSE-поток steer_start / steer_log / steer_done (+ error). Тот же паттерн
 * чтения, что у streamGenerate, но события отдельного типа.
 */
export async function streamHarnessSteer(
  chatId: string,
  payload: { text: string; sessionId?: string | null },
  callbacks: { onEvent: (event: HarnessSteerEvent) => void },
  signal?: AbortSignal,
): Promise<void> {
  let response: Response;
  try {
    const streamHeaders: Record<string, string> = {
      "Content-Type": "application/json",
      Accept: "text/event-stream",
    };
    const streamPin = getAccessPin();
    if (streamPin) streamHeaders["X-Access-Pin"] = streamPin;
    response = await fetch(`${API_BASE}/chats/${encodeURIComponent(chatId)}/harness-steer`, {
      method: "POST",
      headers: streamHeaders,
      body: JSON.stringify(payload),
      signal,
    });
  } catch (error) {
    if ((error as DOMException)?.name === "AbortError") throw error;
    throw new ApiError("Не удалось связаться с агентом. Backend недоступен.");
  }
  if (!response.ok) {
    const text = await response.text();
    let detail = `HTTP ${response.status}`;
    try {
      const parsed = JSON.parse(text);
      detail =
        formatErrorDetail(parsed && typeof parsed === "object" ? parsed.detail ?? parsed : parsed) ||
        detail;
    } catch {
      if (text) detail = text.slice(0, 500);
    }
    throw new ApiError(detail, response.status);
  }
  if (!response.body) {
    throw new ApiError("Браузер не поддерживает потоковый ответ");
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let finished = false;

  const processBlock = (block: string) => {
    if (!block.trim()) return;
    const dataLines: string[] = [];
    for (const line of block.split(/\r?\n/)) {
      if (line.startsWith("data:")) dataLines.push(line.slice(5).trimStart());
    }
    if (!dataLines.length) return;
    const raw = dataLines.join("\n");
    if (!raw || raw === "[DONE]") return;
    let event: HarnessSteerEvent;
    try {
      event = JSON.parse(raw) as HarnessSteerEvent;
    } catch {
      return;
    }
    callbacks.onEvent(event);
    if (event.type === "steer_done" || event.type === "error") finished = true;
  };

  try {
    while (!finished) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let match: RegExpExecArray | null;
      const separator = /\r?\n\r?\n/g;
      let consumed = 0;
      while ((match = separator.exec(buffer)) !== null) {
        processBlock(buffer.slice(consumed, match.index));
        consumed = match.index + match[0].length;
      }
      if (consumed > 0) buffer = buffer.slice(consumed);
    }
    buffer += decoder.decode();
    if (!finished && buffer.trim()) processBlock(buffer);
  } finally {
    reader.releaseLock();
  }
}

export function chatAssetUrl(
  chatId: string,
  chunkIndex: number,
  slot: string,
  download = false,
): string {
  return `${API_BASE}/chats/${encodeURIComponent(chatId)}/assets/${chunkIndex}/${slot}${
    download ? "?download=true" : ""
  }`;
}

export function localAssetUrl(name: string, download = false): string {
  return `${API_BASE}/assets/local/file?name=${encodeURIComponent(name)}${
    download ? "&download=true" : ""
  }`;
}

export function localThumbUrl(name: string, width = 280): string {
  return `${API_BASE}/assets/local/thumb?name=${encodeURIComponent(name)}&w=${width}`;
}

/**
 * Список PNG-страниц `.docx` по его assetId. Работает всегда, даже если
 * `docxPagesUrl` не дожил до следующей загрузки чата: бэкенд берёт исходный
 * файл из `data/attachments` и дорисовывает страницы по требованию.
 */
export function docxPagesUrl(assetId: string): string {
  return `${API_BASE}/assets/docx-pages/${encodeURIComponent(assetId)}`;
}

/** Оригинальный `.docx` из `data/attachments` по его assetId. */
export function docxFileUrl(assetId: string, download = false): string {
  const base = `${API_BASE}/assets/docx-file/${encodeURIComponent(assetId)}`;
  return download ? `${base}?download=true` : base;
}

/** Локальная копия превью `thumb.jpg` (только для разобранных видео). */
export function youtubeThumbUrl(videoId: string): string {
  return `${API_BASE}/youtube/${encodeURIComponent(videoId)}/thumb`;
}

/** JPEG кадра из кэша `data/youtube_cache/{videoId}/frames/`. */
export function youtubeFrameUrl(videoId: string, filename: string): string {
  return `${API_BASE}/youtube/${encodeURIComponent(videoId)}/frames/${encodeURIComponent(filename)}`;
}
