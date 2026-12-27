import { useEffect, useMemo, useRef, useState } from "react";
import {
  Brain,
  Check,
  Coins,
  Cpu,
  Download,
  FolderOpen,
  Gauge,
  Globe,
  Info,
  KeyRound,
  Languages,
  Link2,
  Loader2,
  Lock,
  Maximize2,
  MessageSquare,
  Network,
  PenLine,
  Pencil,
  Pin,
  Play,
  Plus,
  RefreshCw,
  RotateCcw,
  Save,
  Search,
  Send,
  ShoppingBag,
  Sparkles,
  Square,
  Stethoscope,
  Terminal,
  Trash2,
  Upload,
  X,
} from "lucide-react";
import clsx from "clsx";
import { api, extractErrorMessage } from "../lib/api";
import type { CatalogModel } from "../lib/api";
import { useAppStore, useLocalSettings } from "../store/useAppStore";
import { formatNumber } from "../lib/format";
import type { AuthStatus, DeviceRecord, HarnessPreset, HarnessSettings, PythonMode, ResponseVerbosity, SearchMode, SearchProvider, ShopMode, ShopScope, SystemPreset, ThinkingLevel } from "../types";
import CompactionModal from "./CompactionModal";
import FolderBrowserModal from "./FolderBrowserModal";
import Modal from "./Modal";

interface RightPanelProps {
  onClose?: () => void;
  overlay?: boolean;
}

/** Пресет движка локального API: встроенный или пользовательский.
 *  startCommand/stopCommand/processName — для удалённого запуска/остановки
 *  процесса движка (backend/app/routers/system.py :: /api/settings/engine/*).
 *  stopCommand — мягкая CLI-остановка (например, LM Studio: lms unload --all),
 *  выполняется ПЕРЕД принудительным taskkill по processName. */
interface EnginePreset {
  id: string;
  label: string;
  baseUrl: string;
  apiKey?: string;
  startCommand?: string;
  stopCommand?: string;
  processName?: string;
}

// Значения по умолчанию для пресета Strata: используются во встроенном
// пресете ниже и в миграции пустых команд в сохранённых записях localStorage.
const STRATA_START_COMMAND =
  "C:\\Users\\Nekromant\\AppData\\Local\\Programs\\Strata\\strata-desktop.exe";
const STRATA_PROCESS_NAME = "strata-desktop.exe";

// Единый встроенный пресет Basalt: запуск всегда через start_basalt.bat;
// для uncensored/Abliterated-моделей кнопка «⬇ Загрузить» сама поднимает
// движок через start_basalt_uncensored.bat (backend _basalt_load_model),
// отдельного пресета «Basalt (Без цензуры)» больше нет.
// Strata: startCommand — strata-desktop.exe (desktop-приложение поднимает
// Node host на порту 47831 с OpenAI-совместимым API); лаунчеры run-*.bat из
// install-директории НЕ подходят — они стартуют инстанс на порту 8080.
const BUILTIN_PRESETS: EnginePreset[] = [
  {
    id: "basalt",
    label: "Basalt",
    baseUrl: "http://localhost:8080/v1",
    apiKey: "basalt-local",
    startCommand: "C:\\Tools\\Basalt\\start_basalt.bat",
    processName: "basalt.exe",
  },
  {
    id: "lmstudio",
    label: "LM Studio",
    baseUrl: "http://localhost:1234/v1",
    startCommand: "lms server start --port 1234",
    stopCommand: "lms unload --all",
    processName: "LM Studio.exe",
  },
  {
    id: "strata",
    label: "Strata",
    baseUrl: "http://localhost:47831/v1",
    apiKey: "strata-local",
    startCommand: STRATA_START_COMMAND,
    processName: STRATA_PROCESS_NAME,
  },
];

// Пользовательские пресеты движков живут в localStorage (не в data/settings.json:
// это чисто UI-удобство, бэкенд о них ничего не знает).
const ENGINE_PRESETS_STORAGE_KEY = "las-engine-presets";

// Тост авто-переключения модели показывается НЕ более одного раза на страницу:
// модульный флаг переживает закрытие/открытие панели (перемонтирование
// RightPanel), но сбрасывается на F5. После первого авто-переключения id
// модели сразу пишется в настройки/чат — на следующий F5 расхождения уже нет
// и тост не появляется вовсе.
let autoSwitchToastShown = false;

// Правки встроенных пресетов (команда запуска / команда остановки / имя
// процесса) храним как overrides поверх BUILTIN_PRESETS — исходный список
// в коде не меняем.
const ENGINE_PRESET_OVERRIDES_STORAGE_KEY = "las-engine-preset-overrides";

type EnginePresetOverride = Partial<
  Pick<
    EnginePreset,
    "label" | "baseUrl" | "apiKey" | "startCommand" | "stopCommand" | "processName"
  >
>;
type EnginePresetOverrides = Record<string, EnginePresetOverride>;

function loadEnginePresetOverrides(): EnginePresetOverrides {
  try {
    const raw = window.localStorage.getItem(ENGINE_PRESET_OVERRIDES_STORAGE_KEY);
    if (!raw) return {};
    const parsed: unknown = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return {};
    return parsed as EnginePresetOverrides;
  } catch {
    return {};
  }
}

function persistEnginePresetOverrides(overrides: EnginePresetOverrides) {
  try {
    window.localStorage.setItem(ENGINE_PRESET_OVERRIDES_STORAGE_KEY, JSON.stringify(overrides));
  } catch {
    // localStorage может быть недоступен (приватный режим) — не роняем панель.
  }
}

function loadCustomEnginePresets(): EnginePreset[] {
  try {
    const raw = window.localStorage.getItem(ENGINE_PRESETS_STORAGE_KEY);
    if (!raw) return [];
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed
      .filter(
        (item): item is EnginePreset =>
          Boolean(item) &&
          typeof (item as EnginePreset).label === "string" &&
          typeof (item as EnginePreset).baseUrl === "string",
      )
      .map((item, index) => ({
        id: String(item.id || `custom-${index}`),
        label: item.label,
        baseUrl: item.baseUrl,
        apiKey: typeof item.apiKey === "string" && item.apiKey ? item.apiKey : undefined,
        startCommand:
          typeof item.startCommand === "string" && item.startCommand
            ? item.startCommand
            : undefined,
        stopCommand:
          typeof item.stopCommand === "string" && item.stopCommand
            ? item.stopCommand
            : undefined,
        processName:
          typeof item.processName === "string" && item.processName
            ? item.processName
            : undefined,
      }));
  } catch {
    return [];
  }
}

function persistCustomEnginePresets(presets: EnginePreset[]) {
  try {
    window.localStorage.setItem(
      ENGINE_PRESETS_STORAGE_KEY,
      JSON.stringify(
        presets.map(({ id, label, baseUrl, apiKey, startCommand, stopCommand, processName }) => ({
          id,
          label,
          baseUrl,
          apiKey: apiKey ?? "",
          startCommand: startCommand ?? "",
          stopCommand: stopCommand ?? "",
          processName: processName ?? "",
        })),
      ),
    );
  } catch {
    // localStorage может быть недоступен (приватный режим) — не роняем панель.
  }
}

// ─── Миграция устаревших дублей Basalt-пресетов ─────────────────────────────
// Раньше было два встроенных пресета («Basalt (Обычный)» и
// «Basalt (Без цензуры)»); теперь оставлен один «Basalt» (uncensored/Abliterated
// поднимается кнопкой «⬇ Загрузить» через start_basalt_uncensored.bat).
// При загрузке приложения чистим старый кэш localStorage: дубли и overrides
// удалённых id («basalt-uncensored») исчезают, единый «Basalt» остаётся.
const LEGACY_BASEALT_PRESET_IDS = new Set([
  "basalt-uncensored",
  "basalt-normal",
  "basalt-censored",
]);
const LEGACY_BASEALT_LABELS = new Set([
  "basalt (обычный)",
  "basalt (без цензуры)",
  "basalt uncensored",
]);

// Запись относится к Strata: id/label «strata» или порт 47831 в baseUrl
// (кастомный пресет могли назвать как угодно, но URL host-а узнаваем).
function isStrataRecord(id: string, label: string, baseUrl: string): boolean {
  const idFold = id.trim().toLowerCase();
  const labelFold = label.trim().toLowerCase();
  return (
    idFold === "strata" ||
    labelFold === "strata" ||
    baseUrl.toLowerCase().includes(":47831")
  );
}

function migrateEnginePresetStorage() {
  try {
    // 1. Пользовательские пресеты: выбрасываем записи, дублирующие удалённые
    //    встроенные Basalt-пресеты (по id или по старому названию); для
    //    записей Strata с пустыми startCommand/processName заполняем
    //    значения по умолчанию (пользовательские правки не трогаем).
    const raw = window.localStorage.getItem(ENGINE_PRESETS_STORAGE_KEY);
    if (raw) {
      const parsed: unknown = JSON.parse(raw);
      if (Array.isArray(parsed)) {
        let filled = false;
        const cleaned = parsed
          .filter((item) => {
            if (!item || typeof item !== "object") return true;
            const record = item as Record<string, unknown>;
            const id = String(record.id ?? "").trim().toLowerCase();
            const label = String(record.label ?? "").trim().toLowerCase();
            return !LEGACY_BASEALT_PRESET_IDS.has(id) && !LEGACY_BASEALT_LABELS.has(label);
          })
          .map((item) => {
            if (!item || typeof item !== "object") return item;
            const record = item as Record<string, unknown>;
            if (
              !isStrataRecord(
                String(record.id ?? ""),
                String(record.label ?? ""),
                String(record.baseUrl ?? ""),
              )
            ) {
              return item;
            }
            const next = { ...record };
            if (!String(next.startCommand ?? "").trim()) {
              next.startCommand = STRATA_START_COMMAND;
              filled = true;
            }
            if (!String(next.processName ?? "").trim()) {
              next.processName = STRATA_PROCESS_NAME;
              filled = true;
            }
            return next;
          });
        if (cleaned.length !== parsed.length || filled) {
          window.localStorage.setItem(ENGINE_PRESETS_STORAGE_KEY, JSON.stringify(cleaned));
        }
      }
    }
    // 2. Overrides: удаляем записи удалённых встроенных пресетов; для
    //    «basalt» (единый пресет) пользовательские правки сохраняем. Для
    //    Strata-ключей с пустыми startCommand/processName заполняем
    //    значения по умолчанию — встроенный пресет теперь их содержит.
    const rawOverrides = window.localStorage.getItem(ENGINE_PRESET_OVERRIDES_STORAGE_KEY);
    if (rawOverrides) {
      const parsedOverrides: unknown = JSON.parse(rawOverrides);
      if (parsedOverrides && typeof parsedOverrides === "object" && !Array.isArray(parsedOverrides)) {
        const record = parsedOverrides as Record<string, unknown>;
        let changed = false;
        for (const legacyId of LEGACY_BASEALT_PRESET_IDS) {
          if (legacyId in record) {
            delete record[legacyId];
            changed = true;
          }
        }
        for (const [key, value] of Object.entries(record)) {
          if (!value || typeof value !== "object") continue;
          const override = value as Record<string, unknown>;
          if (
            !isStrataRecord(
              key,
              String(override.label ?? ""),
              String(override.baseUrl ?? ""),
            )
          ) {
            continue;
          }
          if (!String(override.startCommand ?? "").trim()) {
            override.startCommand = STRATA_START_COMMAND;
            changed = true;
          }
          if (!String(override.processName ?? "").trim()) {
            override.processName = STRATA_PROCESS_NAME;
            changed = true;
          }
        }
        if (changed) {
          window.localStorage.setItem(
            ENGINE_PRESET_OVERRIDES_STORAGE_KEY,
            JSON.stringify(record),
          );
        }
      }
    }
  } catch {
    // localStorage недоступен или кэш повреждён — работаем с чистого листа.
  }
}

// Миграция — до инициализации состояние пресетов (useState initializers ниже).
migrateEnginePresetStorage();

// 127.0.0.1 и localhost для подсветки активного пресета — один и тот же адрес.
function normalizeUrlForCompare(value: string): string {
  return value
    .trim()
    .toLowerCase()
    .replace(/\/+$/, "")
    .replace("//127.0.0.1", "//localhost");
}

// Каталог уровней мышления. Кнопки в «Параметрах генерации» рисуются
// динамически из thinkingLevels выбранной модели (см. /api/llm/models и
// backend/app/llm.py::model_thinking_profile): у qwen4-35b-a3b-balanced это
// Off/Low/High/XHigh (нативный xhigh), у остальных reasoning-моделей —
// Off/Low/Medium/High/XHigh (программный xhigh).
const THINKING_OPTIONS: Array<{
  value: ThinkingLevel;
  apiName: string;
  label: string;
  hint: string;
}> = [
  { value: "NONE", apiName: "off", label: "Off", hint: "Без размышлений: Temperature и Top P доступны, reasoning_effort=none" },
  { value: "LOW", apiName: "low", label: "Low", hint: "reasoning_effort=low; Temperature и Top P доступны для настройки" },
  { value: "MEDIUM", apiName: "medium", label: "Medium", hint: "reasoning_effort=medium; Temperature и Top P доступны для настройки" },
  { value: "HIGH", apiName: "high", label: "High", hint: "reasoning_effort=high + глубокий разбор сценариев (depth prompting); Temperature скрыта, Max Output Tokens = 65 536" },
  { value: "EXTRA_HIGH", apiName: "xhigh", label: "XHigh", hint: "Максимально глубокий пошаговый разбор, reasoning_effort=high; Temperature скрыта, Max Output Tokens = 65 536" },
];

const SEARCH_MODE_OPTIONS: Array<{ value: SearchMode; label: string; hint: string }> = [
  { value: "auto", label: "Авто", hint: "Поиск, когда вопрос требует свежих фактов: цены, новости, версии, законы" },
  { value: "always", label: "Всегда", hint: "2–3 поисковых запроса перед каждым ответом" },
  {
    value: "deep",
    label: "Deep Research",
    hint: "Адаптивная проверка фактов: раунд широких запросов, уточнения по найденному и третий раунд при противоречиях",
  },
];

// «Вайб-шопинг»: режим витрины и фильтр площадок (глобальные настройки).
const SHOP_MODE_OPTIONS: Array<{ value: ShopMode; label: string; hint: string }> = [
  { value: "off", label: "Выкл", hint: "Товарный поиск и витрина не запускаются даже при включённом веб-поиске" },
  { value: "auto", label: "Авто", hint: "Карточки товаров появляются на покупко-продажные запросы: «купить», «цена», названия площадок" },
  { value: "on", label: "Включён", hint: "Витрина товаров под каждым ответом с веб-поиском" },
];

const SHOP_SCOPE_OPTIONS: Array<{ value: ShopScope; label: string; hint: string }> = [
  { value: "retail", label: "Ритейл с гарантией", hint: "dns-shop.ru, citilink.ru, mvideo.ru, eldorado.ru, re-store.ru" },
  { value: "marketplaces", label: "Маркетплейсы", hint: "wildberries.ru, ozon.ru, market.yandex.ru" },
  { value: "all", label: "Везде (Авто)", hint: "Ритейл с гарантией + маркетплейсы" },
];

// Стильverbosity ответа: жёсткая директива в системном промпте (backend/app/llm.py).
const RESPONSE_VERBOSITY_OPTIONS: Array<{ value: ResponseVerbosity; label: string; hint: string }> = [
  { value: "concise", label: "По делу", hint: "Без вступлений, воды и пересказов: только результат и суть (по умолчанию)" },
  { value: "brief", label: "1–3 фразы", hint: "Максимум 1–3 предложения; лимит вывода урезается до 350 токенов" },
  { value: "detailed", label: "Подробно", hint: "Стандартное поведение: полные ответы без ограничений стиля" },
];

const PYTHON_MODE_OPTIONS: Array<{ value: PythonMode; label: string; hint: string }> = [
  {
    value: "auto",
    label: "Авто",
    hint: "Модель сама решает, когда нужен Python: код выполняется в изолированной песочнице",
  },
  {
    value: "always",
    label: "Всегда",
    hint: "Модель обязана писать и выполнять Python-код перед каждым ответом",
  },
  { value: "off", label: "Выкл", hint: "Без Python-песочницы: код не выполняется" },
];

// Устаревший дублирующий провайдер «SearXNG» (внешний URL) из списка убран:
// основным по умолчанию остаётся локальный стек «SearXNG + Crawl4AI»,
// DuckDuckGo / Brave / Tavily — резервные. Бэкенд значение "searxng" ещё
// принимает, но выбирать его в UI больше не нужно.
const SEARCH_PROVIDER_OPTIONS: Array<{ value: SearchProvider; label: string }> = [
  { value: "searxng_crawl", label: "SearXNG + Crawl4AI (Локально)" },
  { value: "ddgs", label: "DuckDuckGo (без ключа)" },
  { value: "brave", label: "Brave Search" },
  { value: "tavily", label: "Tavily" },
];

const DEFAULT_SEARXNG_URL = "http://localhost:8888";

// Пресеты CLI-агента (Харнес): готовая команда или произвольная своя.
// {prompt} в шаблоне заменяется текстом сообщения при запуске.
const HARNESS_PRESET_OPTIONS: Array<{ value: HarnessPreset; label: string; hint: string }> = [
  { value: "opencode", label: "opencode", hint: 'opencode run "{prompt}"' },
  { value: "claude", label: "claude", hint: 'claude -p "{prompt}"' },
  { value: "gemini", label: "gemini", hint: 'gemini -p "{prompt}"' },
  { value: "custom", label: "custom", hint: "Произвольная команда с подстановкой {prompt}" },
];

function Section({
  title,
  icon,
  action,
  children,
}: {
  title: string;
  icon: React.ReactNode;
  action?: React.ReactNode;
  children: React.ReactNode;
}) {
  return (
    <section className="border-b border-white/[0.06] px-3.5 py-3.5">
      <div className="mb-2.5 flex items-center gap-1.5">
        <span className="section-title">
          {icon}
          {title}
        </span>
        {action ? <div className="ml-auto">{action}</div> : null}
      </div>
      {children}
    </section>
  );
}

function StatRow({ label, value, hint }: { label: string; value: React.ReactNode; hint?: string }) {
  return (
    <div className="flex items-center justify-between gap-3 py-[3px] text-[10.5px]">
      <span className="text-ink-400" title={hint}>
        {label}
      </span>
      <span className="font-mono text-[10.5px] text-ink-200">{value}</span>
    </div>
  );
}

// Имя устройства для списка: старые записи могли сохраниться как «K»
// (User-Agent Reduction в Chrome на Android) — пересобираем понятное имя
// из User-Agent, чтобы в журнале не было бессмысленных букв.
function friendlyDeviceName(device: DeviceRecord): string {
  const name = (device.name || "").trim();
  if (name && name.toUpperCase() !== "K") return name;
  const ua = device.userAgent || "";
  if (/Android/i.test(ua)) {
    return /Chrome|CriOS/i.test(ua) ? "Android (Chrome)" : "Android Смартфон";
  }
  if (/iPhone/i.test(ua)) return "iPhone";
  if (/iPad/i.test(ua)) return "iPad";
  if (/Windows/i.test(ua)) return "Windows ПК (Браузер)";
  if (/Mac OS X|Macintosh/i.test(ua)) return "Mac";
  if (/Linux/i.test(ua)) return "Linux";
  return "Устройство";
}

export default function RightPanel({ onClose, overlay }: RightPanelProps) {
  const doc = useAppStore((state) => state.doc);
  const settingsLoaded = useAppStore((state) => state.settingsLoaded);
  const tokenStats = useAppStore((state) => state.tokenStats);
  const tokenLoading = useAppStore((state) => state.tokenLoading);
  const refreshTokens = useAppStore((state) => state.refreshTokens);
  const models = useAppStore((state) => state.models);
  const modelsLoading = useAppStore((state) => state.modelsLoading);
  const modelsError = useAppStore((state) => state.modelsError);
  const loadModels = useAppStore((state) => state.loadModels);
  const updateLocalApi = useAppStore((state) => state.updateLocalApi);
  const setSystemInstruction = useAppStore((state) => state.setSystemInstruction);
  const settings = useLocalSettings();
  const hasApiKey = useAppStore((state) => state.settings.hasApiKey);
  const saveApiKey = useAppStore((state) => state.saveApiKey);
  const clearApiKey = useAppStore((state) => state.clearApiKey);
  const setNotice = useAppStore((state) => state.setNotice);
  const setError = useAppStore((state) => state.setError);
  const searchProvider = useAppStore((state) => state.settings.searchProvider ?? "searxng_crawl");
  const searxngUrl = useAppStore((state) => state.settings.searxngUrl ?? "");
  const hasBraveApiKey = useAppStore((state) => state.settings.hasBraveApiKey);
  const hasTavilyApiKey = useAppStore((state) => state.settings.hasTavilyApiKey);
  const updateGlobalSettings = useAppStore((state) => state.updateGlobalSettings);
  const vibeShoppingMode = useAppStore((state) => state.settings.vibeShoppingMode ?? "auto");
  const shopScope = useAppStore((state) => state.settings.shopScope ?? "all");
  const shopCity = useAppStore((state) => state.settings.shopCity ?? "");
  const pythonMode = useAppStore((state) => state.pythonMode);
  const setPythonMode = useAppStore((state) => state.setPythonMode);
  const activeId = useAppStore((state) => state.activeId);
  const workspace = useAppStore((state) => state.workspace);
  const workspaceLoading = useAppStore((state) => state.workspaceLoading);
  const refreshWorkspace = useAppStore((state) => state.refreshWorkspace);
  const detachWorkspace = useAppStore((state) => state.detachWorkspace);
  const restoreWorkspaceBackup = useAppStore((state) => state.restoreWorkspaceBackup);
  const compaction = useAppStore((state) => state.compaction);
  const compactionLoading = useAppStore((state) => state.compactionLoading);
  const compactNow = useAppStore((state) => state.compactNow);
  const refreshCompaction = useAppStore((state) => state.refreshCompaction);

  const [baseUrl, setBaseUrl] = useState(settings.baseUrl);
  const [modelDraft, setModelDraft] = useState(settings.model);
  const [modelManual, setModelManual] = useState(false);
  const [temperature, setTemperature] = useState(settings.temperature);
  const [topP, setTopP] = useState(settings.topP);
  const [maxTokens, setMaxTokens] = useState(settings.maxOutputTokens);
  const [contextWindow, setContextWindow] = useState(settings.contextWindow);
  const [systemDraft, setSystemDraft] = useState(
    doc?.chat.systemInstruction?.text ?? "",
  );
  const [keyDraft, setKeyDraft] = useState("");
  const [keySaving, setKeySaving] = useState(false);
  const [searxngDraft, setSearxngDraft] = useState(searxngUrl);
  const [searchKeyDraft, setSearchKeyDraft] = useState("");
  const [searchKeySaving, setSearchKeySaving] = useState(false);
  // «Вайб-шопинг»: город/ПВЗ (черновик поля) и состояние кнопки браузера.
  const [shopCityDraft, setShopCityDraft] = useState(shopCity);
  const [browserOpening, setBrowserOpening] = useState(false);
  const [instructionModalOpen, setInstructionModalOpen] = useState(false);
  const [compactionModalOpen, setCompactionModalOpen] = useState(false);
  const [presets, setPresets] = useState<SystemPreset[]>([]);
  const [presetsLoading, setPresetsLoading] = useState(false);
  const [selectedPresetId, setSelectedPresetId] = useState<string | null>(null);
  const [presetTitle, setPresetTitle] = useState("");
  const [presetSaveState, setPresetSaveState] = useState<
    "idle" | "saving" | "saved" | "error"
  >("idle");
  const [presetError, setPresetError] = useState<string | null>(null);
  const [importingPresets, setImportingPresets] = useState(false);
  const presetSaveSeq = useRef(0);

  // Пресеты движков локального API: встроенные (правятся через overrides в
  // localStorage) + пользовательские (localStorage).
  const [customEnginePresets, setCustomEnginePresets] = useState<EnginePreset[]>(loadCustomEnginePresets);
  const [presetOverrides, setPresetOverrides] = useState<EnginePresetOverrides>(loadEnginePresetOverrides);
  const [opencodeSyncing, setOpencodeSyncing] = useState(false);
  // Выбранный в селекте пресет — по id: для управления движком (старт/стоп)
  // одного URL-совпадения мало (несколько пресетов могут делить один URL).
  const [enginePresetId, setEnginePresetId] = useState<string | null>(null);
  // Редактор пресета движка (создание / правка): команды запуска/остановки и
  // процесс — для любого пресета; название/URL/ключ — только для своих.
  const [presetModal, setPresetModal] = useState<{
    mode: "create" | "edit";
    presetId: string | null;
    isBuiltin: boolean;
    label: string;
    baseUrl: string;
    apiKey: string;
    startCommand: string;
    stopCommand: string;
    processName: string;
  } | null>(null);
  // Удалённый старт/стоп движка (▶/⏹): состояние кнопок + строка статуса.
  const [engineAction, setEngineAction] = useState<"idle" | "starting" | "stopping">("idle");
  const [engineStatus, setEngineStatus] = useState<{
    kind: "ok" | "warn" | "error" | "info";
    text: string;
  } | null>(null);
  // Единый каталог моделей (в памяти + на диске) и ручной Load/Unload. Каталог
  // живёт только в панели: store.models остаётся списком загруженных моделей
  // (его использует генерация); каталог — superset для селекта и кнопок.
  const [catalog, setCatalog] = useState<CatalogModel[] | null>(null);
  const [catalogLoading, setCatalogLoading] = useState(false);
  const [catalogError, setCatalogError] = useState<string | null>(null);
  // Движок работает, даже пока /v1/models пуст (модель ещё грузится): для
  // Strata это процесс strata-desktop.exe или порт 47831 (engineRunning из
  // каталога). Разблокирует кнопку «Выгрузить» до появления моделей в памяти.
  const [catalogEngineRunning, setCatalogEngineRunning] = useState(false);
  const [memoryAction, setMemoryAction] = useState<"idle" | "loading" | "unloading">("idle");
  const [memoryStatus, setMemoryStatus] = useState<{
    kind: "ok" | "warn" | "error" | "info";
    text: string;
  } | null>(null);
  // Чекбокс «Сделать моделью по умолчанию» для «Применить к OpenCode»
  // (по умолчанию выключен: модель только добавляется в provider.<id>.models).
  const [makeDefaultModel, setMakeDefaultModel] = useState(false);

  // Сетевой доступ (Tailscale / LAN): тумблер хоста + PIN для внешних устройств.
  const networkAccessEnabled = useAppStore((state) => state.settings.networkAccessEnabled ?? true);
  const hasNetworkPin = useAppStore((state) => state.settings.hasNetworkPin ?? false);
  const [networkEnabled, setNetworkEnabled] = useState(networkAccessEnabled);
  const [networkSaving, setNetworkSaving] = useState(false);
  const [pinDraft, setPinDraft] = useState("");
  const [pinSaving, setPinSaving] = useState(false);

  // Веб-проводник по папкам ПК + загрузка файлов с телефона (замена tkinter).
  const [folderBrowserOpen, setFolderBrowserOpen] = useState(false);
  const [uploadingFiles, setUploadingFiles] = useState(false);
  const uploadInputRef = useRef<HTMLInputElement | null>(null);
  // Загрузка целой папки с устройства (webkitdirectory) + скачивание ZIP.
  const [uploadingFolder, setUploadingFolder] = useState(false);
  const [downloadingWorkspace, setDownloadingWorkspace] = useState(false);
  const folderInputRef = useRef<HTMLInputElement | null>(null);

  // Доверенные устройства: журнал + статус текущего клиента (isLocal/isTrusted).
  const [authStatus, setAuthStatus] = useState<AuthStatus | null>(null);
  const [devices, setDevices] = useState<DeviceRecord[]>([]);
  const [devicesLoading, setDevicesLoading] = useState(false);
  const [deviceActionId, setDeviceActionId] = useState<string | null>(null);

  // CLI-агент (Харнес): настройки видны и редактируются только при
  // isLocal || isTrusted (тот же гейт, что и у секции сетевого доступа).
  const [harness, setHarness] = useState<HarnessSettings | null>(null);
  const [harnessCmdDraft, setHarnessCmdDraft] = useState("");
  const [harnessSaving, setHarnessSaving] = useState(false);

  const canManageDevices = Boolean(authStatus?.isLocal || authStatus?.isTrusted);

  const refreshDevices = async () => {
    setDevicesLoading(true);
    try {
      const status = await api.getAuthStatus();
      setAuthStatus(status);
      // Гость (не локальный ПК и не доверенное устройство) список устройств
      // не запрашивает: бэкенд вернёт 403 TRUSTED_ONLY, UI-карточка скрыта.
      if (status.isLocal || status.isTrusted) {
        const list = await api.listDevices();
        setDevices(list.devices);
      } else {
        setDevices([]);
      }
    } catch {
      // Панель настроек не должна падать из-за журнала устройств.
    } finally {
      setDevicesLoading(false);
    }
  };

  useEffect(() => {
    void refreshDevices();
  }, []);

  // Настройки CLI-агента подгружаем только для локального ПК / доверенного:
  // гость получит 403 TRUSTED_ONLY, а блок ему не показывается.
  useEffect(() => {
    if (!canManageDevices) return;
    let cancelled = false;
    api
      .getHarnessSettings()
      .then((value) => {
        if (cancelled) return;
        setHarness(value);
        setHarnessCmdDraft(value.harnessCustomCmd);
      })
      .catch(() => {
        // Панель настроек не должна падать из-за настроек харнеса.
      });
    return () => {
      cancelled = true;
    };
  }, [canManageDevices]);

  const saveHarness = async (partial: Partial<HarnessSettings>) => {
    if (!harness || harnessSaving) return;
    setHarnessSaving(true);
    try {
      const next = await api.saveHarnessSettings({ ...harness, ...partial });
      setHarness(next);
      setHarnessCmdDraft(next.harnessCustomCmd);
      setNotice("Настройки CLI-агента сохранены");
    } catch (error) {
      setError(extractErrorMessage(error));
    } finally {
      setHarnessSaving(false);
    }
  };

  const commitHarnessCmd = () => {
    const value = harnessCmdDraft.trim();
    if (!harness || !value || value === harness.harnessCustomCmd) {
      if (harness) setHarnessCmdDraft(harness.harnessCustomCmd);
      return;
    }
    void saveHarness({ harnessCustomCmd: value });
  };

  const applyWorkspaceDir = async (dir: string) => {
    if (!activeId) return;
    setFolderBrowserOpen(false);
    try {
      await api.setChatWorkspace(activeId, dir);
      await refreshWorkspace();
      setNotice(`Рабочая папка привязана: ${dir}`);
    } catch (error) {
      setError(extractErrorMessage(error));
    }
  };

  const handleUploadFiles = async (fileList: FileList | null) => {
    if (!fileList || fileList.length === 0 || uploadingFiles) return;
    setUploadingFiles(true);
    try {
      const result = await api.uploadFsFiles(Array.from(fileList), workspace?.dir ?? null);
      setNotice(
        `Загружено файлов: ${result.saved.length} → ${result.dir}`,
      );
    } catch (error) {
      setError(extractErrorMessage(error));
    } finally {
      setUploadingFiles(false);
      if (uploadInputRef.current) uploadInputRef.current.value = "";
    }
  };

  /** Загрузка папки с устройства: фильтруем мусор зависимостей и отправляем
   *  файлы с относительными путями на /api/fs/upload-workspace. */
  const handleUploadFolder = async (fileList: FileList | null) => {
    if (!fileList || fileList.length === 0 || uploadingFolder || !activeId) return;
    const excludedDirs = new Set(["node_modules", ".venv", "venv", ".git", "__pycache__", "dist"]);
    const files: File[] = [];
    const relativePaths: string[] = [];
    for (const file of Array.from(fileList)) {
      const rel = (file as File & { webkitRelativePath?: string }).webkitRelativePath || file.name;
      const parts = rel.split("/");
      if (parts.some((part) => excludedDirs.has(part))) continue;
      files.push(file);
      relativePaths.push(rel);
    }
    if (!files.length) {
      setNotice("В папке нет файлов (после фильтрации node_modules/.venv/.git/__pycache__/dist)");
      if (folderInputRef.current) folderInputRef.current.value = "";
      return;
    }
    setUploadingFolder(true);
    try {
      const rootName = files[0] ? (files[0] as File & { webkitRelativePath?: string }).webkitRelativePath?.split("/")[0] || "workspace" : "workspace";
      const result = await api.uploadWorkspace(activeId, rootName, files, relativePaths);
      await refreshWorkspace();
      setNotice(
        `Загружена папка: ${result.fileCount} файлов → ${result.path}`,
      );
    } catch (error) {
      setError(extractErrorMessage(error));
    } finally {
      setUploadingFolder(false);
      if (folderInputRef.current) folderInputRef.current.value = "";
    }
  };

  const handleDownloadWorkspace = async () => {
    if (!activeId || downloadingWorkspace) return;
    setDownloadingWorkspace(true);
    try {
      await api.downloadWorkspace(activeId);
    } catch (error) {
      setError(extractErrorMessage(error));
    } finally {
      setDownloadingWorkspace(false);
    }
  };

  const toggleDeviceTrust = async (device: DeviceRecord) => {
    if (deviceActionId) return;
    setDeviceActionId(device.deviceId);
    try {
      await api.trustDevice(device.deviceId, !device.trusted);
      await refreshDevices();
      const name = friendlyDeviceName(device);
      setNotice(
        device.trusted
          ? `Устройство «${name}» удалено из доверенных`
          : `Устройство «${name}» теперь доверенное: может менять PIN`,
      );
    } catch (error) {
      setError(extractErrorMessage(error));
    } finally {
      setDeviceActionId(null);
    }
  };

  const deleteDevice = async (device: DeviceRecord) => {
    if (deviceActionId) return;
    const name = friendlyDeviceName(device);
    if (
      !window.confirm(
        `Удалить запись устройства «${name}» из журнала? само устройство не заблокируется.`,
      )
    ) {
      return;
    }
    setDeviceActionId(device.deviceId);
    try {
      await api.deleteDevice(device.deviceId);
      await refreshDevices();
      setNotice(`Устройство «${name}» удалено из журнала`);
    } catch (error) {
      setError(extractErrorMessage(error));
    } finally {
      setDeviceActionId(null);
    }
  };

  const toggleNetworkAccess = async () => {
    const next = !networkEnabled;
    setNetworkSaving(true);
    try {
      const result = await api.saveNetworkSettings({ networkAccessEnabled: next });
      setNetworkEnabled(result.networkAccessEnabled);
      useAppStore.setState((state) => ({
        settings: { ...state.settings, networkAccessEnabled: result.networkAccessEnabled },
      }));
      setNotice(
        result.networkAccessEnabled
          ? "Сетевой доступ включён (0.0.0.0:8000). Применится после перезапуска сервера."
          : "Сетевой доступ выключен (только 127.0.0.1). Применится после перезапуска сервера.",
      );
    } catch (error) {
      setError(extractErrorMessage(error));
    } finally {
      setNetworkSaving(false);
    }
  };

  const saveNetworkPin = async () => {
    const value = pinDraft.trim();
    if (!value || pinSaving) return;
    setPinSaving(true);
    try {
      const result = await api.saveNetworkSettings({ networkPin: value });
      setPinDraft("");
      useAppStore.setState((state) => ({
        settings: { ...state.settings, hasNetworkPin: result.hasPin },
      }));
      setNotice("PIN-код сохранён. Внешние устройства войдут с ним на экране входа.");
    } catch (error) {
      setError(extractErrorMessage(error));
    } finally {
      setPinSaving(false);
    }
  };

  const clearNetworkPin = async () => {
    setPinSaving(true);
    try {
      const result = await api.saveNetworkSettings({ clearPin: true });
      setPinDraft("");
      useAppStore.setState((state) => ({
        settings: { ...state.settings, hasNetworkPin: result.hasPin },
      }));
      setNotice("PIN-код удалён: внешние устройства получают свободный доступ.");
    } catch (error) {
      setError(extractErrorMessage(error));
    } finally {
      setPinSaving(false);
    }
  };

  useEffect(() => {
    setBaseUrl(settings.baseUrl);
    setModelDraft(settings.model);
    setModelManual(false);
    setTemperature(settings.temperature);
    setTopP(settings.topP);
    setMaxTokens(settings.maxOutputTokens);
    setContextWindow(settings.contextWindow);
  }, [
    doc?.id,
    settings.baseUrl,
    settings.model,
    settings.temperature,
    settings.topP,
    settings.maxOutputTokens,
    settings.contextWindow,
  ]);

  useEffect(() => {
    setSystemDraft(doc?.chat.systemInstruction?.text ?? "");
  }, [doc?.id]);

  useEffect(() => {
    const current = doc?.chat.systemInstruction?.text ?? "";
    if (systemDraft === current) return;
    const timer = setTimeout(() => setSystemInstruction(systemDraft), 500);
    return () => clearTimeout(timer);
  }, [systemDraft, doc?.id, setSystemInstruction]);

  // Библиотека пресетов подгружается при открытии модалки System Instructions.
  useEffect(() => {
    if (!instructionModalOpen) return;
    let cancelled = false;
    setPresetsLoading(true);
    api
      .getSystemPresets()
      .then((response) => {
        if (cancelled) return;
        setPresets(response.presets);
        setPresetError(null);
      })
      .catch((error) => {
        if (!cancelled) setPresetError(extractErrorMessage(error));
      })
      .finally(() => {
        if (!cancelled) setPresetsLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [instructionModalOpen]);

  useEffect(() => {
    setSelectedPresetId(null);
    setPresetTitle("");
    setPresetSaveState("idle");
    setPresetError(null);
  }, [doc?.id]);

  // Автосохранение названия и текста выбранного/создаваемого пресета.
  useEffect(() => {
    if (!instructionModalOpen) return;
    const title = presetTitle.trim();
    if (!title) return;
    const selected = selectedPresetId
      ? presets.find((item) => item.id === selectedPresetId)
      : undefined;
    if (selected && selected.title === title && selected.text === systemDraft) return;
    const timer = setTimeout(() => {
      const seq = ++presetSaveSeq.current;
      setPresetSaveState("saving");
      setPresetError(null);
      api
        .saveSystemPreset({
          id: selectedPresetId ?? undefined,
          title,
          text: systemDraft,
        })
        .then((response) => {
          if (seq !== presetSaveSeq.current) return;
          setPresets(response.presets);
          setSelectedPresetId(response.preset.id);
          setPresetSaveState("saved");
        })
        .catch((error) => {
          if (seq !== presetSaveSeq.current) return;
          setPresetSaveState("error");
          setPresetError(extractErrorMessage(error));
        });
    }, 700);
    return () => clearTimeout(timer);
  }, [
    instructionModalOpen,
    presetTitle,
    systemDraft,
    selectedPresetId,
    presets,
  ]);

  const currentModel = useMemo(
    () => models.find((item) => item.id === settings.model),
    [models, settings.model],
  );

  // Динамический набор кнопок Thinking Level: из thinkingLevels выбранной
  // модели. Модель не найдена в списке (ID введён вручную) — показываем полный
  // стандартный набор; бэкенд при генерации маппит неподдерживаемый уровень
  // безопасно (resolve_model_thinking_level).
  const thinkingOptions = useMemo(() => {
    const levels = currentModel?.thinkingLevels;
    if (!Array.isArray(levels)) return THINKING_OPTIONS;
    const allowed = new Set(levels.map((name) => String(name).toLowerCase()));
    return THINKING_OPTIONS.filter((option) => allowed.has(option.apiName));
  }, [currentModel]);

  const total = tokenStats?.total ?? 0;
  const context = Math.max(2048, settings.contextWindow || 131072);
  // Шаг 6.1А: в окно контекста попадает только активный срез (горячий хвост +
  // компакт + закреплённые), поэтому большой GAS-файл (400–900K ток.) не должен
  // красить индикатор, если активная часть влезает.
  const activeTokens = tokenStats?.activeTokens ?? total;
  const archiveTokens = tokenStats?.archiveTokens ?? total;
  const percent = Math.min(100, Math.round((activeTokens / context) * 100));
  const overLimit = activeTokens > context;
  const nearLimit = percent >= 85;
  const showArchiveLine =
    Boolean(tokenStats) && (archiveTokens > activeTokens || Boolean(tokenStats?.isCompacted));
  const guardMode = tokenStats?.compactionMode === "guard";

  const commitBaseUrl = () => {
    const value = baseUrl.trim();
    if (!value || value === settings.baseUrl) {
      setBaseUrl(settings.baseUrl);
      return;
    }
    updateLocalApi({ baseUrl: value });
  };

  const commitModel = () => {
    const value = modelDraft.trim();
    if (value === settings.model) return;
    updateLocalApi({ model: value });
  };

  const commitTemperature = () => {
    const value = Math.min(2, Math.max(0, Number.isFinite(temperature) ? temperature : 1));
    setTemperature(value);
    if (value !== settings.temperature) updateLocalApi({ temperature: value });
  };

  const commitTopP = () => {
    const value = Math.min(1, Math.max(0, Number.isFinite(topP) ? topP : 0.95));
    setTopP(value);
    if (value !== settings.topP) updateLocalApi({ topP: value });
  };

  const thinkingOn = settings.thinkingLevel !== "NONE";
  // Скрывать Temperature и фиксировать Max Output Tokens = 65 536 СТРОГО для
  // уровней API «high» и «xhigh» (канонические HIGH / EXTRA_HIGH). На
  // Off/Low/Medium слайдер Temperature открыт и редактируем, а в API уходят
  // пользовательские temperature и maxOutputTokens (как и на бэкенде).
  const temperatureLocked =
    settings.thinkingLevel === "HIGH" || settings.thinkingLevel === "EXTRA_HIGH";

  const commitMaxTokens = () => {
    const value = Math.min(262144, Math.max(1, Math.round(maxTokens || 8192)));
    setMaxTokens(temperatureLocked ? 65536 : value);
    if (!temperatureLocked && value !== settings.maxOutputTokens) {
      updateLocalApi({ maxOutputTokens: value });
    }
  };

  const commitContextWindow = () => {
    const value = Math.min(2_000_000, Math.max(2048, Math.round(contextWindow || 131072)));
    setContextWindow(value);
    if (value !== settings.contextWindow) updateLocalApi({ contextWindow: value });
  };

  const closeInstructionModal = () => {
    // Мгновенный flush в systemInstruction.text перед закрытием модалки.
    const current = doc?.chat.systemInstruction?.text ?? "";
    if (systemDraft !== current) setSystemInstruction(systemDraft);

    // Не теряем последние правки названия/текста пресета, если закрыли модалку
    // раньше debounce-таймера.
    const title = presetTitle.trim();
    const selected = selectedPresetId
      ? presets.find((item) => item.id === selectedPresetId)
      : undefined;
    if (title && (!selected || selected.title !== title || selected.text !== systemDraft)) {
      const seq = ++presetSaveSeq.current;
      setPresetSaveState("saving");
      api
        .saveSystemPreset({ id: selectedPresetId ?? undefined, title, text: systemDraft })
        .then((response) => {
          if (seq !== presetSaveSeq.current) return;
          setPresets(response.presets);
          setSelectedPresetId(response.preset.id);
          setPresetSaveState("saved");
        })
        .catch((error) => {
          if (seq !== presetSaveSeq.current) return;
          setPresetSaveState("error");
          setPresetError(extractErrorMessage(error));
        });
    }
    setInstructionModalOpen(false);
  };

  const selectInstructionPreset = (presetId: string) => {
    presetSaveSeq.current += 1;
    setPresetError(null);
    setPresetSaveState("idle");
    if (!presetId) {
      // «+ Создать новую инструкцию»: чистое поле названия и текста.
      setSelectedPresetId(null);
      setPresetTitle("");
      setSystemDraft("");
      if ((doc?.chat.systemInstruction?.text ?? "") !== "") setSystemInstruction("");
      return;
    }
    const preset = presets.find((item) => item.id === presetId);
    if (!preset) return;
    setSelectedPresetId(preset.id);
    setPresetTitle(preset.title);
    setSystemDraft(preset.text);
    // В JSON чата пишется только стандартное systemInstruction.text.
    if ((doc?.chat.systemInstruction?.text ?? "") !== preset.text) {
      setSystemInstruction(preset.text);
    }
  };

  const importInstructionPresets = async () => {
    if (importingPresets) return;
    setImportingPresets(true);
    setPresetError(null);
    try {
      const response = await api.importSystemPresetsFromChats();
      setPresets(response.presets);
      setNotice(
        response.added
          ? `Импортировано пресетов из чатов: ${response.added}`
          : "Новых системных инструкций в чатах не найдено",
      );
    } catch (error) {
      const message = extractErrorMessage(error);
      setPresetError(message);
      setError(message);
    } finally {
      setImportingPresets(false);
    }
  };

  const deleteInstructionPreset = async () => {
    if (!selectedPresetId) return;
    const name = presetTitle.trim() || "этот пресет";
    if (!window.confirm(`Удалить пресет «${name}»? Текст в текущем чате останется.`)) return;
    presetSaveSeq.current += 1;
    try {
      const response = await api.deleteSystemPreset(selectedPresetId);
      setPresets(response.presets);
      setSelectedPresetId(null);
      setPresetTitle("");
      setPresetSaveState("idle");
      setPresetError(null);
      setNotice("Пресет удалён");
    } catch (error) {
      const message = extractErrorMessage(error);
      setPresetError(message);
      setError(message);
    }
  };

  // Встроенные пресеты с учётом пользовательских правок (overrides):
  // команды запуска/остановки и имя процесса редактируются для ЛЮБОГО пресета.
  const mergedBuiltinPresets = useMemo<EnginePreset[]>(
    () =>
      BUILTIN_PRESETS.map((preset) => {
        const override = presetOverrides[preset.id];
        return override ? { ...preset, ...override } : preset;
      }),
    [presetOverrides],
  );
  const allEnginePresets = useMemo(
    () => [...mergedBuiltinPresets, ...customEnginePresets],
    [mergedBuiltinPresets, customEnginePresets],
  );
  // Активный пресет = тот, чей URL совпадает с текущим settings.baseUrl
  // (127.0.0.1 и localhost считаются одним адресом).
  const activeEnginePreset = useMemo(() => {
    const norm = normalizeUrlForCompare(settings.baseUrl);
    return allEnginePresets.find((preset) => normalizeUrlForCompare(preset.baseUrl) === norm) ?? null;
  }, [allEnginePresets, settings.baseUrl]);
  // Пресет, которым управляем (▶/⏹ и редактор): явно выбранный в селекте —
  // приоритетнее URL-совпадения (разные пресеты могут делить один URL).
  const controlEnginePreset = useMemo(() => {
    if (enginePresetId) {
      const selected = allEnginePresets.find((item) => item.id === enginePresetId);
      if (selected) return selected;
    }
    return activeEnginePreset;
  }, [enginePresetId, allEnginePresets, activeEnginePreset]);

  // ─── Единый каталог моделей (в памяти + на диске) ─────────────────────────
  // Бэкенд: GET /api/settings/models/catalog (read-only, без PIN). Тип
  // движка передаём подсказкой из id пресета; если пресет кастомный — бэкенд
  // угадает по порту в baseUrl (1234 → LM Studio, 8080 → Basalt,
  // 47831 → Strata).

  const engineHintFor = (preset: EnginePreset | null): string => {
    const id = (preset?.id ?? "").toLowerCase();
    if (id.startsWith("basalt")) return "basalt";
    if (id.includes("lmstudio") || id.includes("lm-studio") || id.includes("lm studio")) {
      return "lmstudio";
    }
    if (id.includes("strata")) return "strata";
    return "";
  };

  const refreshCatalog = async (
    urlOverride?: string,
    presetOverride?: EnginePreset | null,
  ) => {
    const url = (urlOverride ?? settings.baseUrl).trim();
    if (!url) {
      setCatalog(null);
      setCatalogError(null);
      setCatalogEngineRunning(false);
      return;
    }
    const hint = engineHintFor(presetOverride ?? controlEnginePreset);
    setCatalogLoading(true);
    try {
      const result = await api.getModelCatalog(url, hint || undefined);
      setCatalog(result.models);
      setCatalogError(result.diskError ?? null);
      setCatalogEngineRunning(result.engineRunning ?? result.engineOnline);
      syncModelSelectionWithCatalog(result.models);
    } catch (error) {
      setCatalog(null);
      setCatalogError(extractErrorMessage(error));
      setCatalogEngineRunning(false);
    } finally {
      setCatalogLoading(false);
    }
  };

  // Автовыбор модели при обновлении каталога: если текущая settings.model
  // отсутствует в новом каталоге (смена пресета/движка, перезапуск, загрузка
  // другой модели) — переключаемся на первую доступную: в приоритете модели,
  // уже загруженные в память (loaded=true), иначе — первая из каталога (в
  // сводном каталоге «в памяти» идут первыми). Ручной ввод ID не трогаем.
  //
  // Защита от «тост на каждом F5»:
  //  * до загрузки настроек (settingsLoaded=false) молчим — settings ещё
  //    дефолтные (model=""), и «автовыбор» сработал бы на пустом движении;
  //  * пустая текущая модель — тихий выбор без тоста (это не «предыдущая
  //    недоступна», а первый запуск);
  //  * совпадение без учёта регистра — тихая нормализация id (пишем точный
  //    id каталога в настройки/чат), без тоста;
  //  * реальное расхождение — тост не более одного раза на страницу
  //    (модульный флаг autoSwitchToastShown), и новый id сразу персистится
  //    через updateLocalApi (чат + глобальные настройки).
  const syncModelSelectionWithCatalog = (items: CatalogModel[]) => {
    if (!settingsLoaded || modelManual || !items.length) return;
    const current = settings.model.trim();
    const persist = (modelId: string) => {
      setModelDraft(modelId);
      // doc ещё не загружен (окно F5): updateChat — no-op, но updateLocalApi
      // всё равно пишет глобальные настройки; после загрузки чата расхождение
      // локального localApi.model пересинхронизируется эффектом по doc?.id.
      updateLocalApi({ model: modelId });
    };
    if (!current) {
      const preferred = items.find((item) => item.loaded) ?? items[0];
      if (preferred) persist(preferred.id);
      return;
    }
    if (items.some((item) => item.id === current)) return;
    const sameIgnoreCase = items.find(
      (item) => item.id.toLowerCase() === current.toLowerCase(),
    );
    if (sameIgnoreCase) {
      persist(sameIgnoreCase.id);
      return;
    }
    const preferred = items.find((item) => item.loaded) ?? items[0];
    if (!preferred || preferred.id === current) return;
    persist(preferred.id);
    if (!autoSwitchToastShown) {
      autoSwitchToastShown = true;
      setNotice(`Модель переключена на ${preferred.id} (предыдущая недоступна у этого движка)`);
    }
  };

  // Каталог перезагружается при смене Base URL / управляемого пресета и после
  // операций Load/Unload и старта/остановки движка (см. хендлеры ниже). До
  // загрузки настроек (F5)baseUrl — дефолтный LM Studio, запрос преждевременен.
  useEffect(() => {
    if (!settingsLoaded) return;
    void refreshCatalog();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [settingsLoaded, settings.baseUrl, controlEnginePreset?.id]);

  // После загрузки чата локальный localApi.model чата перекрывает глобальный
  // (устаревший id из сохранённой сессии): пересинхронизируем выбор с уже
  // полученным каталогом — иначе до первого ручного обновления панели виден
  // «пропавший» выбор, а тост прыгает при каждом F5.
  useEffect(() => {
    if (!settingsLoaded || !catalog?.length) return;
    syncModelSelectionWithCatalog(catalog);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [doc?.id, settingsLoaded, catalog]);

  // Опции селекта модели: каталог (память+диск), fallback — store.models
  // (только загруженные, loaded=true).
  const modelOptions = useMemo<CatalogModel[]>(() => {
    if (catalog && catalog.length) return catalog;
    return models.map((item) => ({ ...item, loaded: true }));
  }, [catalog, models]);
  const loadedModelCount = useMemo(
    () => (catalog ? catalog.filter((item) => item.loaded).length : models.length),
    [catalog, models],
  );
  // Выбранный id модели (селект или ручной ввод) — для кнопки «Загрузить».
  const selectedModelId = (modelManual ? modelDraft.trim() : settings.model).trim();

  // Текущий управляемый движок — Strata (id/лейбл пресета или порт 47831 в
  // baseUrl). У Strata «Выгрузить» разблокирован, пока движок работает
  // (engineRunning), даже если /v1/models пуст: модель ещё грузится в память,
  // но инстансы/процесс уже есть — выгрузка штатная операция.
  const isStrataEngine =
    engineHintFor(controlEnginePreset) === "strata" ||
    settings.baseUrl.toLowerCase().includes(":47831");
  const strataEngineRunning = isStrataEngine && catalogEngineRunning;
  const canUnloadModels =
    memoryAction === "idle" && (loadedModelCount > 0 || strataEngineRunning);

  const applyEnginePreset = async (preset: EnginePreset) => {
    setBaseUrl(preset.baseUrl);
    const urlChanged = preset.baseUrl !== settings.baseUrl;
    if (urlChanged) updateLocalApi({ baseUrl: preset.baseUrl });
    let keySaved = false;
    if (preset.apiKey && !hasApiKey) {
      setKeyDraft(preset.apiKey);
      keySaved = await saveApiKey(preset.apiKey);
      if (keySaved) setNotice(`${preset.label}: ключ ${preset.apiKey} сохранён`);
    }
    // При смене URL модели перезагружает сам updateLocalApi; после сохранения
    // ключа или без смены URL обновляем список с автовыбором первой модели.
    if (!urlChanged || keySaved) await loadModels(true, true);
  };

  // «+ Пресет»: полноценный редактор вместо window.prompt — название, URL,
  // ключ, команда запуска, команда остановки и имя процесса (последние три —
  // для ▶/⏹ управления).
  const openCreatePresetModal = () => {
    const url = baseUrl.trim();
    if (!url) {
      setNotice("Сначала укажите Base URL, потом сохраняйте пресет");
      return;
    }
    setPresetModal({
      mode: "create",
      presetId: null,
      isBuiltin: false,
      label: "",
      baseUrl: url,
      // Ключом считаем то, что введено в поле API Key на момент создания.
      apiKey: keyDraft.trim(),
      startCommand: "",
      stopCommand: "",
      processName: "",
    });
  };

  const openEditPresetModal = (preset: EnginePreset) => {
    const isBuiltin = BUILTIN_PRESETS.some((item) => item.id === preset.id);
    setPresetModal({
      mode: "edit",
      presetId: preset.id,
      isBuiltin,
      label: preset.label,
      baseUrl: preset.baseUrl,
      apiKey: preset.apiKey ?? "",
      startCommand: preset.startCommand ?? "",
      stopCommand: preset.stopCommand ?? "",
      processName: preset.processName ?? "",
    });
  };

  const savePresetModal = () => {
    const draft = presetModal;
    if (!draft) return;
    const label = draft.label.trim();
    const url = draft.baseUrl.trim();
    const startCommand = draft.startCommand.trim();
    const stopCommand = draft.stopCommand.trim();
    const processName = draft.processName.trim();
    if (draft.mode === "create") {
      if (!label || !url) {
        setNotice("Укажите название и Base URL пресета");
        return;
      }
      const preset: EnginePreset = {
        id: `custom-${Date.now().toString(36)}`,
        label,
        baseUrl: url,
        apiKey: draft.apiKey.trim() || undefined,
        startCommand: startCommand || undefined,
        stopCommand: stopCommand || undefined,
        processName: processName || undefined,
      };
      const next = [...customEnginePresets, preset];
      setCustomEnginePresets(next);
      persistCustomEnginePresets(next);
      setEnginePresetId(preset.id);
      setNotice(`Пресет «${label}» сохранён (${url})`);
    } else if (draft.isBuiltin && draft.presetId) {
      // Правки встроенного пресета — как overrides поверх BUILTIN_PRESETS;
      // название/URL/ключ встроенных пресетов не редактируются.
      const next: EnginePresetOverrides = {
        ...presetOverrides,
        [draft.presetId]: {
          startCommand: startCommand || undefined,
          stopCommand: stopCommand || undefined,
          processName: processName || undefined,
        },
      };
      setPresetOverrides(next);
      persistEnginePresetOverrides(next);
      setNotice(`Пресет «${label}» обновлён: команды запуска/остановки и процесс сохранены`);
    } else if (draft.presetId) {
      const next = customEnginePresets.map((item) =>
        item.id === draft.presetId
          ? {
              ...item,
              label: label || item.label,
              baseUrl: url || item.baseUrl,
              apiKey: draft.apiKey.trim() || undefined,
              startCommand: startCommand || undefined,
              stopCommand: stopCommand || undefined,
              processName: processName || undefined,
            }
          : item,
      );
      setCustomEnginePresets(next);
      persistCustomEnginePresets(next);
      setNotice(`Пресет «${label}» обновлён`);
    }
    setPresetModal(null);
  };

  const deleteEnginePreset = (presetId: string) => {
    const preset = customEnginePresets.find((item) => item.id === presetId);
    if (!preset) return;
    if (!window.confirm(`Удалить пресет «${preset.label}»? Base URL никуда не изменится.`)) return;
    const next = customEnginePresets.filter((item) => item.id !== presetId);
    setCustomEnginePresets(next);
    persistCustomEnginePresets(next);
    setNotice("Пресет движка удалён");
  };

  // ─── Удалённый старт/стоп движка (▶/⏹ под селектором пресетов) ────────────
  // Бэкенд: POST /api/settings/engine/start|stop (PIN-защита). Команда
  // запускается в новом окне консоли и переживает перезапуск сервера.

  const startEngine = async () => {
    const preset = controlEnginePreset;
    if (!preset || engineAction !== "idle") return;
    const command = (preset.startCommand ?? "").trim();
    if (!command) {
      setEngineStatus({
        kind: "warn",
        text: `У пресета «${preset.label}» нет команды запуска — заполните её в редакторе (карандаш)`,
      });
      return;
    }
    setEngineAction("starting");
    setEngineStatus({ kind: "info", text: "Запускаю движок… жду готовности API (до 25 с)" });
    try {
      const result = await api.startEngine({
        baseUrl: preset.baseUrl,
        startCommand: command,
        stopCommand: (preset.stopCommand ?? "").trim() || undefined,
        processName: (preset.processName ?? "").trim() || undefined,
        engine: engineHintFor(preset) || undefined,
      });
      if (result.ready) {
        setEngineStatus({
          kind: "ok",
          text: `Движок готов: ${result.modelCount ?? 0} моделей${
            result.stoppedPrevious ? " · предыдущий процесс остановлен" : ""
          }`,
        });
        // Успешный старт — автоматически обновляем список моделей.
        await loadModels(true, true);
      } else {
        setEngineStatus({
          kind: "warn",
          text: "Процесс запущен, но /v1/models не ответил за 25 с — движок ещё грузится; обновите список моделей позже",
        });
      }
      // Каталог (память+диск) тоже обновляем: после старта состав «в памяти»
      // изменился.
      void refreshCatalog(preset.baseUrl, preset);
    } catch (error) {
      setEngineStatus({ kind: "error", text: extractErrorMessage(error) });
    } finally {
      setEngineAction("idle");
    }
  };

  const stopEngine = async () => {
    const preset = controlEnginePreset;
    if (!preset || engineAction !== "idle") return;
    const processName = (preset.processName ?? "").trim();
    const stopCommand = (preset.stopCommand ?? "").trim();
    if (!processName && !stopCommand) {
      setEngineStatus({
        kind: "warn",
        text: `У пресета «${preset.label}» не заданы ни процесс, ни команда остановки — заполните их в редакторе (карандаш)`,
      });
      return;
    }
    setEngineAction("stopping");
    setEngineStatus({
      kind: "info",
      text: stopCommand
        ? `Останавливаю ${processName || preset.label}: сначала команда остановки, затем процесс…`
        : `Останавливаю ${processName}…`,
    });
    try {
      const result = await api.stopEngine({
        processName: processName || undefined,
        stopCommand: stopCommand || undefined,
        baseUrl: preset.baseUrl,
        engine: engineHintFor(preset) || undefined,
      });
      if (!result.wasRunning) {
        setEngineStatus({
          kind: "info",
          text: result.stopCommandDone
            ? `${processName || preset.label} не был запущен — команда остановки выполнена`
            : `${processName || preset.label} не был запущен — останавливать нечего`,
        });
      } else if (result.resourcesReleased) {
        setEngineStatus({ kind: "ok", text: `${processName} остановлен, ресурсы освобождены` });
      } else {
        setEngineStatus({ kind: "warn", text: `${processName} ещё не завершился — попробуйте ещё раз` });
      }
      // После остановки движка «в памяти» пусто — обновляем каталог.
      void refreshCatalog(preset.baseUrl, preset);
    } catch (error) {
      setEngineStatus({ kind: "error", text: extractErrorMessage(error) });
    } finally {
      setEngineAction("idle");
    }
  };

  // ─── Ручной Load/Unload моделей в память движка (кнопки под селектом) ────
  // Бэкенд: POST /api/settings/models/load|unload (PIN-защита). После операции
  // автоматически обновляем и каталог (статусы «в памяти»/«на диске»), и список
  // моделей store (загруженные — для генерации).

  const loadSelectedModel = async () => {
    if (memoryAction !== "idle") return;
    const url = settings.baseUrl.trim();
    if (!url) {
      setMemoryStatus({ kind: "warn", text: "Сначала укажите Base URL" });
      return;
    }
    if (!selectedModelId) {
      setMemoryStatus({ kind: "warn", text: "Сначала выберите модель в списке или введите ID" });
      return;
    }
    const hint = engineHintFor(controlEnginePreset);
    setMemoryAction("loading");
    setMemoryStatus({
      kind: "info",
      text:
        hint === "basalt"
          ? `Загружаю ${selectedModelId} в память Basalt… (34 ГБ — может занять несколько минут)`
          : `Загружаю ${selectedModelId} в память движка…`,
    });
    try {
      const result = await api.loadModelIntoMemory({
        modelId: selectedModelId,
        baseUrl: url,
        engine: hint || undefined,
      });
      if (result.loaded === false) {
        setMemoryStatus({
          kind: "warn",
          text: `${selectedModelId}: команда выполнена, но модель не появилась в /v1/models за время ожидания — обновите каталог позже`,
        });
      } else {
        setMemoryStatus({ kind: "ok", text: `${selectedModelId} загружена в память` });
      }
      await Promise.all([refreshCatalog(url, controlEnginePreset), loadModels(true)]);
    } catch (error) {
      setMemoryStatus({ kind: "error", text: extractErrorMessage(error) });
      void refreshCatalog(url, controlEnginePreset);
    } finally {
      setMemoryAction("idle");
    }
  };

  const unloadModelsFromMemory = async () => {
    if (memoryAction !== "idle") return;
    const url = settings.baseUrl.trim();
    if (!url) {
      setMemoryStatus({ kind: "warn", text: "Сначала укажите Base URL" });
      return;
    }
    const hint = engineHintFor(controlEnginePreset);
    setMemoryAction("unloading");
    setMemoryStatus({ kind: "info", text: "Выгружаю модели из памяти движка…" });
    try {
      const result = await api.unloadModelFromMemory({
        baseUrl: url,
        engine: hint || undefined,
      });
      if (result.wasRunning === false) {
        setMemoryStatus({ kind: "info", text: "В памяти нет моделей — выгружать нечего" });
      } else if (result.unloaded) {
        setMemoryStatus({ kind: "ok", text: "Модели выгружены, ресурсы освобождены" });
      } else {
        setMemoryStatus({ kind: "warn", text: "Не удалось выгрузить модели — попробуйте ещё раз" });
      }
      await Promise.all([refreshCatalog(url, controlEnginePreset), loadModels(true)]);
    } catch (error) {
      setMemoryStatus({ kind: "error", text: extractErrorMessage(error) });
      void refreshCatalog(url, controlEnginePreset);
    } finally {
      setMemoryAction("idle");
    }
  };

  // «↻ Применить к OpenCode»: активный Base URL / ключ / модель → opencode.json
  // проекта и глобальный %USERPROFILE%\.config\opencode\opencode.json.
  const applyToOpenCode = async () => {
    if (opencodeSyncing) return;
    const url = baseUrl.trim() || settings.baseUrl;
    const model = (modelManual ? modelDraft.trim() : settings.model) || modelDraft.trim();
    if (!url) {
      setNotice("Укажите Base URL перед синхронизацией с OpenCode");
      return;
    }
    // Фиксируем несохранённые черновики, чтобы в конфиг ушло актуальное значение.
    commitBaseUrl();
    if (modelManual) commitModel();
    setOpencodeSyncing(true);
    try {
      const result = await api.syncOpenCode({
        baseUrl: url,
        apiKey: keyDraft.trim() || undefined,
        model,
        providerId: activeEnginePreset?.id ?? undefined,
        providerName: activeEnginePreset?.label ?? undefined,
        // Чекбокс «Сделать моделью по умолчанию»: выключен — только добавляем
        // модель в provider.<id>.models; включён — меняем ещё корневой "model".
        setDefaultModel: makeDefaultModel,
      });
      const providers = result.patched.map((item) => item.provider).join(", ");
      // modelAdded: в конфиге не было такой модели — добавили полный шаблон
      // (tool_call/reasoning/modalities/limit/variants). Существующая запись
      // пользователя остаётся нетронутой; корневой "model" обновляется только
      // по флагу «по умолчанию».
      const modelNote = !model
        ? ""
        : result.patched.every((item) => item.modelAdded)
          ? ` · модель ${model} добавлена с полным шаблоном`
          : result.patched.some((item) => item.modelAdded)
            ? ` · модель ${model} добавлена там, где не было`
            : ` · модель ${model} (существующая запись сохранена)`;
      const defaultNote = !makeDefaultModel || !model
        ? ""
        : result.patched.some((item) => item.defaultModelChanged)
          ? ` · модель по умолчанию: ${model}`
          : ` · корневая модель уже "${model}" — не менялась`;
      setNotice(
        `OpenCode синхронизирован: провайдер ${providers}${modelNote}${defaultNote} (${result.patched.length} конфиг.${result.skipped.length ? `, пропущено: ${result.skipped.length}` : ""})`,
      );
    } catch (error) {
      setError(extractErrorMessage(error));
    } finally {
      setOpencodeSyncing(false);
    }
  };

  const handleSaveKey = async () => {
    const key = keyDraft.trim();
    if (!key || keySaving) return;
    setKeySaving(true);
    try {
      const ok = await saveApiKey(key);
      if (ok) {
        setKeyDraft("");
        setNotice("API-ключ сохранён глобально");
      }
    } finally {
      setKeySaving(false);
    }
  };

  const commitSearxngUrl = () => {
    const value = searxngDraft.trim();
    if (value === searxngUrl) return;
    void updateGlobalSettings({ searxngUrl: value });
    setNotice("Адрес SearXNG сохранён");
  };

  // «Вайб-шопинг»: город/ПВЗ для витрины товаров (пустое значение — дефолт).
  const commitShopCity = () => {
    const value = shopCityDraft.trim() || "Тольятти";
    setShopCityDraft(value);
    if (value === shopCity) return;
    void updateGlobalSettings({ shopCity: value });
    setNotice("Город / ПВЗ сохранён");
  };

  // Видимое окно Chromium с постоянным профилем ./crawl4ai_profile: капча,
  // город/ПВЗ и аккаунты вручную; cookies остаются для фонового Crawl4AI.
  const openBrowserProfile = async () => {
    if (browserOpening) return;
    setBrowserOpening(true);
    try {
      const result = await api.openBrowserProfile();
      setNotice(
        result.alreadyOpen
          ? "Окно браузера уже открыто"
          : "Окно Chromium открыто: капча, город/ПВЗ и аккаунты — в нём",
      );
    } catch (error) {
      setError(extractErrorMessage(error) || "Не удалось открыть профиль браузера");
    } finally {
      setBrowserOpening(false);
    }
  };

  const saveSearchKey = async () => {
    const key = searchKeyDraft.trim();
    if (!key || searchKeySaving) return;
    setSearchKeySaving(true);
    try {
      const payload = searchProvider === "brave" ? { braveApiKey: key } : { tavilyApiKey: key };
      await updateGlobalSettings(payload);
      setSearchKeyDraft("");
      setNotice("Ключ поискового провайдера сохранён");
    } finally {
      setSearchKeySaving(false);
    }
  };

  const clearSearchKey = async () => {
    const payload =
      searchProvider === "brave" ? { clearBraveApiKey: true } : { clearTavilyApiKey: true };
    await updateGlobalSettings(payload);
    setNotice("Ключ поискового провайдера удалён");
  };

  return (
    <aside
      className={clsx(
        "flex h-full flex-none flex-col border-l border-white/[0.07]",
        // В мобильной шторке фон полностью непрозрачный: без backdrop-blur
        // поверх чата (слабый смартфон не должен композитить слои).
        overlay ? "bg-[#0d1117]" : "bg-[#080d19]/85 backdrop-blur-xl",
        overlay ? "w-full max-w-[100vw]" : "w-[352px]",
      )}
    >
      <div className="flex flex-none items-center gap-2 border-b border-white/[0.06] px-3.5 py-3">
        <div className="flex h-7 w-7 items-center justify-center rounded-lg border border-white/10 bg-white/[0.035]">
          <Gauge size={14} className="text-ink-300" />
        </div>
        <div className="min-w-0 flex-1">
          <div className="text-[12px] font-semibold text-ink-100">Контекст и модель</div>
          <div className="text-[9px] text-ink-500">токены · system · локальный API</div>
        </div>
        {overlay ? (
          <button type="button" className="icon-btn" onClick={onClose} title="Закрыть">
            <X size={16} />
          </button>
        ) : null}
      </div>

      <div className="min-h-0 flex-1 overflow-y-auto">
        <Section
          title="Токены контекста"
          icon={<Coins size={12} />}
          action={
            <button
              type="button"
              className="icon-btn h-6 w-6"
              onClick={() => void refreshTokens()}
              disabled={tokenLoading || !doc}
              title="Пересчитать токены"
            >
              <RefreshCw size={12} className={tokenLoading ? "spin" : undefined} />
            </button>
          }
        >
          <div className="rounded-xl border border-white/[0.08] bg-white/[0.022] p-3">
            <div className="flex items-end justify-between">
              <div>
                <div className="font-mono text-[24px] font-semibold leading-none text-ink-100">
                  {tokenStats ? formatNumber(activeTokens) : "—"}
                </div>
                <div className="mt-1 text-[9.5px] uppercase tracking-wider text-ink-500">
                  токенов в активном контексте
                </div>
              </div>
              <div className="text-right text-[9.5px] text-ink-400">
                <div>
                  окно{" "}
                  <span className="font-mono text-ink-200">{formatNumber(context)}</span>
                </div>
                <div className={clsx(overLimit ? "text-rose-300" : nearLimit ? "text-amber-300" : "")}>
                  {percent}% занято
                </div>
              </div>
            </div>

            <div className="mt-2.5 h-1.5 overflow-hidden rounded-full bg-white/[0.07]">
              <div
                className={clsx(
                  "h-full rounded-full transition-all duration-300",
                  overLimit
                    ? "bg-rose-400"
                    : nearLimit
                      ? "bg-amber-300"
                      : "bg-gradient-to-r from-accent-500 to-sky-400",
                )}
                style={{ width: `${percent}%` }}
              />
            </div>

            {showArchiveLine ? (
              <div className="mt-2 flex items-center gap-1.5 text-[10px] text-ink-400">
                <span>
                  Всего в файле:{" "}
                  <span className="font-mono text-ink-200">{formatNumber(archiveTokens)}</span> ток.
                </span>
                {tokenStats?.isCompacted ? (
                  <span
                    className="chip py-0.5 text-[9px] text-sky-300"
                    title="Середина диалога сжата в память чата — в запрос уходит выжимка, а не архив"
                  >
                    Сжато
                  </span>
                ) : null}
                {guardMode ? (
                  <span
                    className="chip py-0.5 text-[9px] text-amber-300"
                    title="Архив больше 85K токенов — в запрос автоматически берётся только активный хвост"
                  >
                    Авто-срез &gt;85K
                  </span>
                ) : null}
              </div>
            ) : null}

            <div className="mt-2.5 grid grid-cols-2 gap-x-4">
              <StatRow label="Система" value={tokenStats ? formatNumber(tokenStats.system) : "—"} />
              <StatRow label="Сообщения" value={tokenStats ? formatNumber(tokenStats.messages) : "—"} />
              <StatRow label="Вложения" value={tokenStats ? formatNumber(tokenStats.attachments) : "—"} />
              <StatRow label="Изображения" value={tokenStats ? formatNumber(tokenStats.images) : "—"} />
              <StatRow label="Файлы" value={tokenStats ? formatNumber(tokenStats.files) : "—"} />
              <StatRow
                label="URL"
                value={tokenStats ? formatNumber(tokenStats.urls) : "—"}
                hint="Текст страниц по ссылкам из сообщений; добавляется только в контекст модели"
              />
              <StatRow
                label="Мысли"
                value={tokenStats ? formatNumber(tokenStats.thoughts) : "—"}
                hint="Мысли хранятся в JSON, но не передаются в контекст модели"
              />
            </div>

            <div className="mt-2 flex items-center gap-1.5 border-t border-white/[0.06] pt-2 text-[9px] text-ink-500">
              <Info size={10} />
              {tokenStats?.approximate
                ? `приблизительная оценка${tokenStats.tokenizer ? ` · ${tokenStats.tokenizer}` : ""}`
                : "tiktoken · точный подсчёт"}
              {overLimit ? (
                <span className="ml-auto text-rose-300">превышено окно контекста</span>
              ) : null}
            </div>
          </div>
        </Section>

        <Section
          title="Память чата (Компактинг)"
          icon={<Pin size={12} />}
          action={
            <button
              type="button"
              className="icon-btn h-6 w-6"
              onClick={() => void refreshCompaction()}
              disabled={compactionLoading || !doc}
              title="Обновить данные памяти чата"
            >
              <RefreshCw size={12} className={compactionLoading ? "spin" : undefined} />
            </button>
          }
        >
          <div className="rounded-xl border border-white/[0.08] bg-white/[0.022] p-3">
            <div className="text-[10.5px] leading-relaxed text-ink-300">
              {compaction?.exists ? (
                <>
                  Середина диалога сжата до сообщения{" "}
                  <span className="font-mono text-ink-200">{compaction.compactedUntilIndex}</span> ·{" "}
                  <span className="font-mono text-ink-200">{formatNumber(compaction.originalTokens)}</span>{" "}
                  →{" "}
                  <span className="font-mono text-ink-200">{formatNumber(compaction.compactedTokens)}</span>{" "}
                  ток. · закреплено{" "}
                  <span className="font-mono text-ink-200">{compaction.pinnedIndices.length}</span>.
                  Оригинальный файл чата не изменяется.
                </>
              ) : (
                <>
                  Сжатия ещё нет — в запрос уходит весь активный хвост переписки.
                  «Сжать сейчас» сохранит ранние сообщения в виде выжимки и договорённостей.
                </>
              )}
            </div>
            <div className="mt-2.5 flex items-center gap-2">
              <button
                type="button"
                className="btn text-[10.5px]"
                onClick={() => void compactNow()}
                disabled={compactionLoading || !doc}
                title="Модель перескажет середину диалога; оригинальный чат GAS не трогается"
              >
                {compactionLoading ? <Loader2 size={12} className="spin" /> : <Sparkles size={12} />}
                Сжать сейчас
              </button>
              <button
                type="button"
                className="btn text-[10.5px]"
                onClick={() => setCompactionModalOpen(true)}
                disabled={!doc}
                title="Просмотр и ручное редактирование пересказа, договорённостей и стиля"
              >
                <Brain size={12} />
                Договорённости и выжимка
              </button>
            </div>
          </div>
        </Section>

        <Section
          title="System Instructions"
          icon={<Sparkles size={12} />}
          action={
            <button
              type="button"
              className="icon-btn h-6 w-6"
              onClick={() => setInstructionModalOpen(true)}
              disabled={!doc}
              title="Развернуть редактор системной инструкции"
            >
              <Maximize2 size={12} />
            </button>
          }
        >
          <textarea
            className="field min-h-[92px] resize-y text-[11.5px] leading-relaxed"
            value={systemDraft}
            onChange={(event) => setSystemDraft(event.target.value)}
            placeholder="Системная инструкция для этого чата…"
            spellCheck={false}
            disabled={!doc}
            rows={4}
          />
          <div className="mt-1.5 flex items-center gap-2 text-[9px] text-ink-500">
            <span>{systemDraft.length.toLocaleString("ru-RU")} символов</span>
            <span className="ml-auto">systemInstruction.text · автосохранение</span>
          </div>
        </Section>

        <Section
          title="Локальный API"
          icon={<Cpu size={12} />}
          action={
            <span
              className={clsx(
                "h-1.5 w-1.5 rounded-full",
                modelsError ? "bg-rose-400" : models.length ? "bg-emerald-400" : "bg-ink-600",
              )}
              title={modelsError ? "Нет подключения" : models.length ? "API доступен" : "Нет данных"}
            />
          }
        >
          <div className="space-y-2.5">
            <div>
              <label className="mb-1 block text-[9.5px] uppercase tracking-wider text-ink-500">
                Base URL
              </label>
              <input
                className="field font-mono text-[11px]"
                value={baseUrl}
                onChange={(event) => setBaseUrl(event.target.value)}
                onBlur={commitBaseUrl}
                onKeyDown={(event) => {
                  if (event.key === "Enter") {
                    event.preventDefault();
                    event.currentTarget.blur();
                  }
                }}
                placeholder="http://localhost:1234/v1"
                spellCheck={false}
              />
              <div className="mt-1.5 flex items-center gap-1.5">
                <select
                  className="field flex-1 py-1 text-[10.5px]"
                  value={enginePresetId ?? activeEnginePreset?.id ?? ""}
                  onChange={(event) => {
                    const nextId = event.target.value || null;
                    setEnginePresetId(nextId);
                    const preset = allEnginePresets.find((item) => item.id === event.target.value);
                    if (preset) void applyEnginePreset(preset);
                  }}
                  title="Пресет движка локального API: Base URL (+ ключ) и перезагрузка списка моделей"
                >
                  <option value="">— свой URL —</option>
                  <optgroup label="Встроенные">
                    {mergedBuiltinPresets.map((preset) => (
                      <option key={preset.id} value={preset.id}>
                        {preset.label}
                      </option>
                    ))}
                  </optgroup>
                  {customEnginePresets.length ? (
                    <optgroup label="Мои пресеты">
                      {customEnginePresets.map((preset) => (
                        <option key={preset.id} value={preset.id}>
                          {preset.label}
                        </option>
                      ))}
                    </optgroup>
                  ) : null}
                </select>
                <button
                  type="button"
                  className="btn h-[30px] flex-none px-2 text-[10px]"
                  onClick={openCreatePresetModal}
                  title="Новый пресет движка: название, Base URL, ключ, команды запуска/остановки и имя процесса"
                >
                  <Plus size={10} />
                  Пресет
                </button>
                <button
                  type="button"
                  className="icon-btn h-[30px] w-[30px] flex-none"
                  onClick={() => controlEnginePreset && openEditPresetModal(controlEnginePreset)}
                  disabled={!controlEnginePreset}
                  title="Редактировать выбранный пресет: команды запуска/остановки и процесс — для любого; для своих — также название/URL/ключ"
                >
                  <Pencil size={11} />
                </button>
              </div>

              {/* Удалённый старт/стоп движка выбранного пресета (▶/⏹). */}
              <div className="mt-1.5 flex items-center gap-1.5">
                <button
                  type="button"
                  className="btn flex-1 text-[10px]"
                  onClick={() => void startEngine()}
                  disabled={!controlEnginePreset || engineAction !== "idle"}
                  title={
                    controlEnginePreset
                      ? "Сначала мягко остановит предыдущее (stopCommand, затем taskkill при необходимости), запустит команду пресета в новом окне консоли с живыми логами (переживёт перезапуск LAS) и подождёт готовности /v1/models до 25 с"
                      : "Сначала выберите пресет движка"
                  }
                >
                  {engineAction === "starting" ? (
                    <Loader2 size={11} className="spin" />
                  ) : (
                    <Play size={11} />
                  )}
                  Запустить движок
                </button>
                <button
                  type="button"
                  className="btn flex-1 text-[10px]"
                  onClick={() => void stopEngine()}
                  disabled={!controlEnginePreset || engineAction !== "idle"}
                  title={
                    controlEnginePreset
                      ? "Сначала выполнит команду остановки пресета (если задана, 10 с), затем при необходимости добьёт процесс taskkill /F /T /IM и проверит, что ресурсы (GPU/память) реально освобождены"
                      : "Сначала выберите пресет движка"
                  }
                >
                  {engineAction === "stopping" ? (
                    <Loader2 size={11} className="spin" />
                  ) : (
                    <Square size={11} />
                  )}
                  Остановить движок
                </button>
              </div>
              {engineStatus ? (
                <div
                  className={clsx(
                    "mt-1 flex items-center gap-1 text-[9px]",
                    engineStatus.kind === "ok" && "text-emerald-300/90",
                    engineStatus.kind === "warn" && "text-amber-300/90",
                    engineStatus.kind === "error" && "text-rose-300/90",
                    engineStatus.kind === "info" && "text-ink-400",
                  )}
                >
                  {engineAction !== "idle" ? (
                    <Loader2 size={10} className="flex-none spin" />
                  ) : engineStatus.kind === "ok" ? (
                    <Check size={10} className="flex-none" />
                  ) : (
                    <Info size={10} className="flex-none" />
                  )}
                  <span className="truncate" title={engineStatus.text}>
                    {engineStatus.text}
                  </span>
                </div>
              ) : null}
              {customEnginePresets.length ? (
                <div className="mt-1 flex flex-wrap gap-1">
                  {customEnginePresets.map((preset) => (
                    <span
                      key={preset.id}
                      className={clsx(
                        "inline-flex items-center gap-1 rounded-full border border-white/10 bg-white/[0.04] py-0.5 pl-2 pr-1 text-[9.5px] text-ink-300",
                        controlEnginePreset?.id === preset.id &&
                          "border-accent-400/40 bg-accent-500/10 text-accent-200",
                      )}
                    >
                      <button
                        type="button"
                        className="hover:text-white"
                        title={preset.baseUrl}
                        onClick={() => {
                          // Чип = тот же выбор, что и в селекте: ▶/⏹ и карандаш
                          // редактора управляют controlEnginePreset.
                          setEnginePresetId(preset.id);
                          void applyEnginePreset(preset);
                        }}
                      >
                        {preset.label}
                      </button>
                      <button
                        type="button"
                        className="rounded-full p-0.5 text-ink-500 hover:text-white"
                        title="Редактировать пресет: URL, ключ, команда запуска и процесс"
                        onClick={() => openEditPresetModal(preset)}
                      >
                        <Pencil size={9} />
                      </button>
                      <button
                        type="button"
                        className="rounded-full p-0.5 text-ink-500 hover:text-rose-300"
                        title="Удалить пресет"
                        onClick={() => deleteEnginePreset(preset.id)}
                      >
                        <X size={9} />
                      </button>
                    </span>
                  ))}
                </div>
              ) : null}
            </div>

            <div>
              <div className="mb-1 flex items-center justify-between">
                <label className="text-[9.5px] uppercase tracking-wider text-ink-500">Модель</label>
                <div className="flex items-center gap-2">
                  {modelOptions.length ? (
                    <button
                      type="button"
                      className={clsx(
                        "inline-flex items-center gap-1 text-[9.5px] text-ink-400 hover:text-white",
                        modelManual && "text-accent-200",
                      )}
                      onClick={() => {
                        if (modelManual) commitModel();
                        setModelManual((value) => !value);
                      }}
                      title={modelManual ? "Выбрать модель из списка" : "Ввести ID модели вручную"}
                    >
                      <PenLine size={10} />
                      вручную
                    </button>
                  ) : null}
                  <button
                    type="button"
                    className="inline-flex items-center gap-1 text-[9.5px] text-ink-400 hover:text-white"
                    onClick={() => {
                      void loadModels(true);
                      void refreshCatalog();
                    }}
                    disabled={modelsLoading || catalogLoading}
                    title="Обновить список моделей (память + диск)"
                  >
                    <RefreshCw
                      size={10}
                      className={modelsLoading || catalogLoading ? "spin" : undefined}
                    />
                    обновить
                  </button>
                </div>
              </div>
              {modelOptions.length && !modelManual ? (
                <select
                  className="field font-mono text-[11px]"
                  value={settings.model}
                  onChange={(event) => {
                    setModelDraft(event.target.value);
                    updateLocalApi({ model: event.target.value });
                  }}
                >
                  {settings.model &&
                  !modelOptions.some((item) => item.id === settings.model) ? (
                    <option value={settings.model}>{settings.model} (текущая)</option>
                  ) : null}
                  {!settings.model ? <option value="">— выберите модель —</option> : null}
                  {modelOptions.map((item) => (
                    <option key={item.id} value={item.id}>
                      {item.loaded ? "●" : "○"} {item.id} (
                      {item.loaded ? "в памяти" : "на диске"})
                      {item.name && item.name !== item.id ? ` — ${item.name}` : ""}
                    </option>
                  ))}
                </select>
              ) : (
                <input
                  className="field font-mono text-[11px]"
                  value={modelDraft}
                  onChange={(event) => setModelDraft(event.target.value)}
                  onBlur={commitModel}
                  onKeyDown={(event) => {
                    if (event.key === "Enter") {
                      event.preventDefault();
                      event.currentTarget.blur();
                    }
                  }}
                  placeholder="название модели"
                  list="model-options"
                  spellCheck={false}
                />
              )}
              <datalist id="model-options">
                {modelOptions.map((item) => (
                  <option key={item.id} value={item.id}>
                    {item.name}
                  </option>
                ))}
              </datalist>
              <div className="mt-1 flex items-center gap-1.5 text-[9px] text-ink-500">
                {modelsLoading || catalogLoading ? (
                  <>
                    <Loader2 size={10} className="spin" /> загружаю список…
                  </>
                ) : modelsError ? (
                  <span className="truncate text-rose-300/90" title={modelsError}>
                    {modelsError}
                  </span>
                ) : modelOptions.length ? (
                  <span>
                    {modelOptions.length} моделей · в памяти {loadedModelCount}
                    {catalogError ? (
                      <span className="text-amber-300/80" title={catalogError}>
                        {" "}
                        · диск: {catalogError}
                      </span>
                    ) : null}
                    {currentModel?.contextLength
                      ? ` · контекст ${formatNumber(currentModel.contextLength)}`
                      : ""}
                  </span>
                ) : (
                  <span>список пуст — введите ID вручную</span>
                )}
              </div>
              {/* Ручной Load/Unload моделей в память движка. LM Studio:
                  lms load/unload --all (GUI остаётся открытым); Basalt:
                  добитие basalt.exe + запуск лаунчера; Strata: загрузка
                  через Node host и выгрузка ВСЕХ инстансов — кнопка
                  «Выгрузить» разблокирована, пока движок работает, даже
                  если /v1/models пуст (модель ещё грузится). Под PIN-
                  защитой. */}
              <div className="mt-1.5 flex items-center gap-1.5">
                <button
                  type="button"
                  className="btn flex-1 text-[10px]"
                  onClick={() => void loadSelectedModel()}
                  disabled={memoryAction !== "idle" || !selectedModelId}
                  title={
                    selectedModelId
                      ? "Загрузить выбранную модель в память движка (LM Studio: сначала unload всех, затем lms load; Basalt: запуск подходящего лаунчера, ожидание до 240 с)"
                      : "Сначала выберите модель в списке или введите ID"
                  }
                >
                  {memoryAction === "loading" ? (
                    <Loader2 size={11} className="spin" />
                  ) : (
                    <Download size={11} />
                  )}
                  Загрузить
                </button>
                <button
                  type="button"
                  className="btn flex-1 text-[10px]"
                  onClick={() => void unloadModelsFromMemory()}
                  disabled={!canUnloadModels}
                  title={
                    loadedModelCount
                      ? "Выгрузить модели из памяти движка и освободить ресурсы (LM Studio: lms unload --all, GUI остаётся открытым; Basalt: остановка basalt.exe; Strata: выгрузка всех инстансов)"
                      : strataEngineRunning
                        ? "Движок Strata работает (модель ещё грузится или /v1/models пуст) — выгрузить инстансы из памяти"
                        : "В памяти движка нет загруженных моделей"
                  }
                >
                  {memoryAction === "unloading" ? (
                    <Loader2 size={11} className="spin" />
                  ) : (
                    <Upload size={11} />
                  )}
                  Выгрузить
                </button>
              </div>
              {memoryStatus ? (
                <div
                  className={clsx(
                    "mt-1 flex items-center gap-1 text-[9px]",
                    memoryStatus.kind === "ok" && "text-emerald-300/90",
                    memoryStatus.kind === "warn" && "text-amber-300/90",
                    memoryStatus.kind === "error" && "text-rose-300/90",
                    memoryStatus.kind === "info" && "text-ink-400",
                  )}
                >
                  {memoryAction !== "idle" ? (
                    <Loader2 size={10} className="flex-none spin" />
                  ) : memoryStatus.kind === "ok" ? (
                    <Check size={10} className="flex-none" />
                  ) : (
                    <Info size={10} className="flex-none" />
                  )}
                  <span className="truncate" title={memoryStatus.text}>
                    {memoryStatus.text}
                  </span>
                </div>
              ) : null}
            </div>

            <div>
              <label className="mb-1 flex items-center gap-1 text-[9.5px] uppercase tracking-wider text-ink-500">
                <KeyRound size={10} />
                API Key
                {hasApiKey ? <span className="text-emerald-300/80">· задан</span> : null}
              </label>
              <div className="flex gap-1.5">
                <input
                  type="password"
                  className="field font-mono text-[11px]"
                  value={keyDraft}
                  onChange={(event) => setKeyDraft(event.target.value)}
                  onKeyDown={(event) => {
                    if (event.key === "Enter") {
                      event.preventDefault();
                      void handleSaveKey();
                    }
                  }}
                  placeholder={hasApiKey ? "•••••••• (заменить)" : "необязательно"}
                  autoComplete="off"
                  spellCheck={false}
                />
                <button
                  type="button"
                  className="btn h-[34px] px-2"
                  onClick={() => void handleSaveKey()}
                  disabled={!keyDraft.trim() || keySaving}
                  title="Сохранить ключ"
                >
                  {keySaving ? <Loader2 size={12} className="spin" /> : <Save size={12} />}
                </button>
                {hasApiKey ? (
                  <button
                    type="button"
                    className="btn h-[34px] px-2 text-rose-300/90"
                    onClick={() => {
                      void clearApiKey();
                      setNotice("API-ключ удалён");
                    }}
                    title="Удалить ключ"
                  >
                    <X size={12} />
                  </button>
                ) : null}
              </div>
              <div className="mt-1 text-[9px] text-ink-600">
                Ключ хранится глобально в data/settings.json, не в JSON чата.
              </div>
            </div>

            <div>
              {/* «Сделать моделью по умолчанию» (по умолчанию выкл): без него
                  модель только добавляется в provider.<id>.models, корневой
                  "model" в opencode.json не меняется. */}
              <label
                className="mb-1.5 flex cursor-pointer items-center gap-1.5 text-[10px] text-ink-300"
                title="Выключено: модель только добавляется в список провайдера. Включено: она ещё становится корневым «model» в обоих конфигах."
              >
                <input
                  type="checkbox"
                  className="h-3 w-3 flex-none accent-accent-400"
                  checked={makeDefaultModel}
                  onChange={(event) => setMakeDefaultModel(event.target.checked)}
                />
                Сделать моделью по умолчанию
              </label>
              <button
                type="button"
                className="btn w-full text-[10.5px]"
                onClick={() => void applyToOpenCode()}
                disabled={opencodeSyncing}
                title="Синхронизировать Base URL, ключ и модель в opencode.json проекта и глобальный конфиг opencode"
              >
                {opencodeSyncing ? (
                  <Loader2 size={12} className="spin" />
                ) : (
                  <RefreshCw size={12} />
                )}
                Применить к OpenCode
              </button>
              <div className="mt-1 text-[9px] text-ink-600">
                Обновит провайдер с этим baseURL в opencode.json проекта и в
                %USERPROFILE%\.config\opencode\opencode.json; остальные провайдеры
                не меняются. Без чекбокса модель только добавляется в список
                провайдера, корневая модель остаётся прежней.
              </div>
            </div>
          </div>
        </Section>

        <Section title="Параметры генерации" icon={<Brain size={12} />}>
          <div className="space-y-3">
            <div
              className={clsx(
                "rounded-xl border p-2.5 transition-colors",
                thinkingOn
                  ? "border-violet-300/25 bg-violet-400/[0.06]"
                  : "border-white/[0.08] bg-white/[0.02]",
              )}
            >
              <div className="flex items-center gap-1.5 text-[11px] font-medium text-ink-100">
                <Brain size={12} className="text-violet-300" />
                Thinking Level
              </div>
              <div className="mt-0.5 text-[9.5px] leading-relaxed text-ink-500">
                {temperatureLocked
                  ? "Глубокое размышление: Temperature скрыта и не отправляется, Max Output Tokens фиксируется на 65 536, в API передаётся reasoning_effort."
                  : thinkingOn
                    ? "Размышление включено: в API передаётся reasoning_effort выбранного уровня, Temperature и Top P доступны для настройки."
                    : "Мышление выключено: Temperature и Top P доступны, в API передаётся reasoning_effort=none."}
              </div>
              <div className="mt-2 flex flex-wrap gap-1">
                {thinkingOptions.map((option) => (
                  <button
                    key={option.value}
                    type="button"
                    title={
                      option.value === "EXTRA_HIGH" && currentModel?.nativeXhigh
                        ? "Нативный reasoning_effort=xhigh (Qwen4): модель глубоко рассуждает сама, без текстового костыля; фиксация temperature и правило «несколько вариантов решения» сохраняются"
                        : option.hint
                    }
                    className={clsx("chip py-0.5 text-[9.5px]", {
                      "border-violet-300/45 bg-violet-400/15 text-violet-100":
                        settings.thinkingLevel === option.value,
                    })}
                    onClick={() => updateLocalApi({ thinkingLevel: option.value })}
                  >
                    {option.label}
                  </button>
                ))}
                {thinkingOptions.length === 0 ? (
                  <span className="text-[9.5px] text-ink-500">
                    Модель без поддержки reasoning — генерация с reasoning_effort=none.
                  </span>
                ) : null}
              </div>
            </div>

            {/* Стиль ответа:verbosity-директива в системном промпте (+ капы max_tokens). */}
            <div className="rounded-xl border border-white/[0.08] bg-white/[0.02] p-2.5">
              <div className="flex items-center gap-1.5 text-[11px] font-medium text-ink-100">
                <MessageSquare size={12} className="text-cyan-300" />
                Стиль ответа
              </div>
              <div className="mt-0.5 text-[9.5px] leading-relaxed text-ink-500">
                {settings.responseVerbosity === "brief"
                  ? "Максимум 1–3 предложения, лимит вывода 350 токенов."
                  : settings.responseVerbosity === "detailed"
                    ? "Стандартное поведение: полные ответы без ограничений."
                    : "Без воды и вступлений: только результат и суть."}
              </div>
              <div className="mt-2 flex flex-wrap gap-1">
                {RESPONSE_VERBOSITY_OPTIONS.map((option) => (
                  <button
                    key={option.value}
                    type="button"
                    title={option.hint}
                    className={clsx("chip py-0.5 text-[9.5px]", {
                      "border-cyan-300/45 bg-cyan-400/15 text-cyan-100":
                        settings.responseVerbosity === option.value,
                    })}
                    onClick={() => updateLocalApi({ responseVerbosity: option.value })}
                  >
                    {option.label}
                  </button>
                ))}
              </div>
            </div>

            {/* «Чистый русский»: системная директива против CJK-иероглифов и
                случайных англицизмов в русских ответах (по умолчанию вкл.). */}
            <label
              className="flex cursor-pointer items-start gap-2 rounded-xl border border-white/[0.08] bg-white/[0.02] p-2.5 transition-colors hover:border-white/[0.14]"
              title="Директива системного промпта: грамотный русский без китайских иероглифов и случайных английских слов; технические термины — с переводом и оригиналом в скобках."
            >
              <input
                type="checkbox"
                className="mt-0.5 h-3.5 w-3.5 flex-none accent-accent-400"
                checked={settings.cleanRussian}
                onChange={(event) => updateLocalApi({ cleanRussian: event.target.checked })}
              />
              <span className="min-w-0">
                <span className="flex items-center gap-1.5 text-[11px] font-medium text-ink-100">
                  <Languages size={12} className="text-emerald-300" />
                  Чистый русский
                </span>
                <span className="mt-0.5 block text-[9.5px] leading-relaxed text-ink-500">
                  Без китайских иероглифов и случайных английских слов внутри
                  русских предложений; термины — с переводом и оригиналом в
                  скобках. Имена файлов, команд и кода не трогаются.
                </span>
              </span>
            </label>

            {/* «Режим Диагноста»: директива — при описании проблемы/ошибки без
                ключевых вводных (логи, конфиг, версии, железо) модель сначала
                задаёт точные диагностические вопросы, а не выдаёт простыню
                советов. По умолчанию выключен: при включённом Веб-поиске
                диагностика и так входит в выдержки поиска. */}
            <label
              className="flex cursor-pointer items-start gap-2 rounded-xl border border-white/[0.08] bg-white/[0.02] p-2.5 transition-colors hover:border-white/[0.14]"
              title="Директива системного промпта: если описана проблема/баг/ошибка, но нет ключевых вводных (логи, конфиг, версии, железо, контекст) — вместо длинных советов наугад модель назовёт 2–3 гипотезы и задаст 3–4 точных диагностических вопроса. Работает и без веб-поиска."
            >
              <input
                type="checkbox"
                className="mt-0.5 h-3.5 w-3.5 flex-none accent-accent-400"
                checked={settings.diagnosticMode}
                onChange={(event) => updateLocalApi({ diagnosticMode: event.target.checked })}
              />
              <span className="min-w-0">
                <span className="flex items-center gap-1.5 text-[11px] font-medium text-ink-100">
                  <Stethoscope size={12} className="text-amber-300" />
                  Режим Диагноста
                </span>
                <span className="mt-0.5 block text-[9.5px] leading-relaxed text-ink-500">
                  При описании проблемы или ошибки без вводных (логи, конфиг,
                  версии, железо) — не советы наугад, а 2–3 гипотезы и 3–4
                  точных диагностических вопроса. Работает без веб-поиска.
                </span>
              </span>
            </label>

            {temperatureLocked ? (
              <div className="flex items-center gap-2 rounded-lg border border-violet-300/15 bg-violet-400/[0.04] px-2.5 py-2 text-[9.5px] text-violet-200/80">
                <Lock size={11} />
                Temperature скрыта и не отправляется. Max Output Tokens = 65 536.
              </div>
            ) : (
              <div>
                <div className="mb-1 flex items-center justify-between text-[10px]">
                  <span className="text-ink-400">Temperature</span>
                  <span className="font-mono text-ink-200">{temperature.toFixed(2)}</span>
                </div>
                <input
                  type="range"
                  min={0}
                  max={2}
                  step={0.05}
                  value={temperature}
                  onChange={(event) => setTemperature(Number(event.target.value))}
                  onPointerUp={commitTemperature}
                  onBlur={commitTemperature}
                  onKeyUp={commitTemperature}
                />
              </div>
            )}

            <div>
              <div className="mb-1 flex items-center justify-between text-[10px]">
                <span className="text-ink-400">Top P</span>
                <span className="font-mono text-ink-200">{topP.toFixed(2)}</span>
              </div>
              <input
                type="range"
                min={0}
                max={1}
                step={0.01}
                value={topP}
                onChange={(event) => setTopP(Number(event.target.value))}
                onPointerUp={commitTopP}
                onBlur={commitTopP}
                onKeyUp={commitTopP}
              />
            </div>

            <div className="grid grid-cols-2 gap-2">
              <div>
                <label className="mb-1 flex items-center gap-1 text-[9.5px] uppercase tracking-wider text-ink-500">
                  Max Output
                  {temperatureLocked ? <Lock size={9} /> : null}
                </label>
                <input
                  type="number"
                  className="field font-mono text-[11px] disabled:opacity-60"
                  value={temperatureLocked ? 65536 : maxTokens}
                  min={1}
                  max={262144}
                  step={256}
                  disabled={temperatureLocked}
                  onChange={(event) => setMaxTokens(Number(event.target.value))}
                  onBlur={commitMaxTokens}
                  onKeyDown={(event) => {
                    if (event.key === "Enter") event.currentTarget.blur();
                  }}
                />
              </div>
              <div>
                <label className="mb-1 block text-[9.5px] uppercase tracking-wider text-ink-500">
                  Context Window
                </label>
                <input
                  type="number"
                  className="field font-mono text-[11px]"
                  value={contextWindow}
                  min={2048}
                  max={2_000_000}
                  step={1024}
                  onChange={(event) => setContextWindow(Number(event.target.value))}
                  onBlur={commitContextWindow}
                  onKeyDown={(event) => {
                    if (event.key === "Enter") event.currentTarget.blur();
                  }}
                />
              </div>
            </div>

            <div className="flex items-center gap-3 rounded-lg border border-white/[0.07] bg-white/[0.018] px-2.5 py-2">
              <div className="min-w-0 flex-1">
                <div className="flex items-center gap-1.5 text-[10.5px] text-ink-200">
                  <Send size={11} className="text-ink-400" />
                  Отправлять вложения
                </div>
                <div className="mt-0.5 text-[9px] text-ink-500">
                  Изображения и текстовые файлы попадут в контекст модели.
                </div>
              </div>
              <button
                type="button"
                className="toggle"
                data-on={settings.sendAttachments}
                onClick={() =>
                  updateLocalApi({ sendAttachments: !settings.sendAttachments })
                }
                role="switch"
                aria-checked={settings.sendAttachments}
              />
            </div>

            <div className="flex items-center gap-3 rounded-lg border border-white/[0.07] bg-white/[0.018] px-2.5 py-2">
              <div className="min-w-0 flex-1">
                <div className="flex items-center gap-1.5 text-[10.5px] text-ink-200">
                  <Link2 size={11} className="text-ink-400" />
                  URL Context
                </div>
                <div className="mt-0.5 text-[9px] text-ink-500">
                  Ссылки из сообщений загружаются и добавляют текст страниц в контекст модели.
                  JSON чата не меняется; ссылки можно исключать прямо в ленте.
                </div>
              </div>
              <button
                type="button"
                className="toggle"
                data-on={settings.urlContext}
                onClick={() => updateLocalApi({ urlContext: !settings.urlContext })}
                role="switch"
                aria-checked={settings.urlContext}
              />
            </div>
          </div>
        </Section>

        <Section title="Web Search" icon={<Globe size={12} />}>
          <div className="space-y-2.5">
            <div className="flex items-center gap-3 rounded-lg border border-white/[0.07] bg-white/[0.018] px-2.5 py-2">
              <div className="min-w-0 flex-1">
                <div className="flex items-center gap-1.5 text-[10.5px] text-ink-200">
                  <Search size={11} className="text-ink-400" />
                  Веб-поиск перед ответом
                </div>
                <div className="mt-0.5 text-[9px] text-ink-500">
                  Ответы с актуальными фактами и кликабельными ссылками [N] на источники.
                </div>
              </div>
              <button
                type="button"
                className="toggle"
                data-on={settings.searchEnabled}
                onClick={() =>
                  updateLocalApi({ searchEnabled: !settings.searchEnabled })
                }
                role="switch"
                aria-checked={settings.searchEnabled}
              />
            </div>

            <div>
              <label className="mb-1 block text-[9.5px] uppercase tracking-wider text-ink-500">
                Режим
              </label>
              <div className="flex flex-wrap gap-1">
                {SEARCH_MODE_OPTIONS.map((option) => (
                  <button
                    key={option.value}
                    type="button"
                    title={option.hint}
                    className={clsx("chip py-0.5 text-[9.5px]", {
                      "border-accent-400/40 bg-accent-500/10 text-accent-200":
                        settings.searchMode === option.value,
                    })}
                    onClick={() => updateLocalApi({ searchMode: option.value })}
                  >
                    {option.label}
                  </button>
                ))}
              </div>
            </div>

            <div>
              <label className="mb-1 block text-[9.5px] uppercase tracking-wider text-ink-500">
                Провайдер
              </label>
              <select
                className="field text-[11px]"
                value={searchProvider}
                onChange={(event) =>
                  void updateGlobalSettings({
                    searchProvider: event.target.value as SearchProvider,
                  })
                }
              >
                {SEARCH_PROVIDER_OPTIONS.map((option) => (
                  <option key={option.value} value={option.value}>
                    {option.label}
                  </option>
                ))}
              </select>
            </div>

            {searchProvider === "searxng_crawl" ? (
              <div className="rounded-lg border border-white/[0.07] bg-white/[0.018] px-2.5 py-2 text-[9px] leading-relaxed text-ink-500">
                Локальный стек в Docker: SearXNG (http://127.0.0.1:8888) + Crawl4AI
                (http://127.0.0.1:11235, cookies в ./crawl4ai_profile). Контейнеры
                поднимаются автоматически (docker compose up -d в корне проекта);
                при отказе поиск уходит в резерв (DuckDuckGo → Wikipedia).
              </div>
            ) : null}

            {searchProvider === "searxng" ? (
              <div>
                <label className="mb-1 block text-[9.5px] uppercase tracking-wider text-ink-500">
                  SearXNG URL
                </label>
                <div className="flex gap-1.5">
                  <input
                    className="field font-mono text-[11px]"
                    value={searxngDraft}
                    onChange={(event) => setSearxngDraft(event.target.value)}
                    onBlur={commitSearxngUrl}
                    onKeyDown={(event) => {
                      if (event.key === "Enter") {
                        event.preventDefault();
                        commitSearxngUrl();
                      }
                    }}
                    placeholder={DEFAULT_SEARXNG_URL}
                    spellCheck={false}
                  />
                  <button
                    type="button"
                    className="btn h-[34px] px-2"
                    onClick={commitSearxngUrl}
                    title="Сохранить адрес SearXNG"
                  >
                    <Save size={12} />
                  </button>
                </div>
                <div className="mt-1 text-[9px] text-ink-600">
                  Нужен включённый JSON-формат: search.formats: [html, json].
                </div>
              </div>
            ) : null}

            {searchProvider === "brave" || searchProvider === "tavily" ? (
              <div>
                <label className="mb-1 flex items-center gap-1 text-[9.5px] uppercase tracking-wider text-ink-500">
                  <KeyRound size={10} />
                  {searchProvider === "brave" ? "Brave" : "Tavily"} API Key
                  {(searchProvider === "brave" ? hasBraveApiKey : hasTavilyApiKey) ? (
                    <span className="text-emerald-300/80">· задан</span>
                  ) : null}
                </label>
                <div className="flex gap-1.5">
                  <input
                    type="password"
                    className="field font-mono text-[11px]"
                    value={searchKeyDraft}
                    onChange={(event) => setSearchKeyDraft(event.target.value)}
                    onKeyDown={(event) => {
                      if (event.key === "Enter") {
                        event.preventDefault();
                        void saveSearchKey();
                      }
                    }}
                    placeholder={
                      (searchProvider === "brave" ? hasBraveApiKey : hasTavilyApiKey)
                        ? "•••••••• (заменить)"
                        : "ключ api"
                    }
                    autoComplete="off"
                    spellCheck={false}
                  />
                  <button
                    type="button"
                    className="btn h-[34px] px-2"
                    onClick={() => void saveSearchKey()}
                    disabled={!searchKeyDraft.trim() || searchKeySaving}
                    title="Сохранить ключ"
                  >
                    {searchKeySaving ? <Loader2 size={12} className="spin" /> : <Save size={12} />}
                  </button>
                  {(searchProvider === "brave" ? hasBraveApiKey : hasTavilyApiKey) ? (
                    <button
                      type="button"
                      className="btn h-[34px] px-2 text-rose-300/90"
                      onClick={() => void clearSearchKey()}
                      title="Удалить ключ"
                    >
                      <X size={12} />
                    </button>
                  ) : null}
                </div>
                <div className="mt-1 text-[9px] text-ink-600">
                  Ключ хранится глобально в data/settings.json и не отдаётся в API.
                </div>
              </div>
            ) : null}
          </div>
        </Section>

        <Section title="Вайб-шопинг" icon={<ShoppingBag size={12} />}>
          <div className="space-y-2.5">
            <div>
              <label className="mb-1 block text-[9.5px] uppercase tracking-wider text-ink-500">
                Режим
              </label>
              <div className="flex flex-wrap gap-1">
                {SHOP_MODE_OPTIONS.map((option) => (
                  <button
                    key={option.value}
                    type="button"
                    title={option.hint}
                    className={clsx("chip py-0.5 text-[9.5px]", {
                      "border-accent-400/40 bg-accent-500/10 text-accent-200":
                        vibeShoppingMode === option.value,
                    })}
                    onClick={() =>
                      void updateGlobalSettings({ vibeShoppingMode: option.value })
                    }
                  >
                    {option.label}
                  </button>
                ))}
              </div>
            </div>

            <div>
              <label className="mb-1 block text-[9.5px] uppercase tracking-wider text-ink-500">
                Площадки
              </label>
              <div className="flex flex-wrap gap-1">
                {SHOP_SCOPE_OPTIONS.map((option) => (
                  <button
                    key={option.value}
                    type="button"
                    title={option.hint}
                    className={clsx("chip py-0.5 text-[9.5px]", {
                      "border-accent-400/40 bg-accent-500/10 text-accent-200":
                        shopScope === option.value,
                    })}
                    onClick={() => void updateGlobalSettings({ shopScope: option.value })}
                  >
                    {option.label}
                  </button>
                ))}
              </div>
            </div>

            <div>
              <label className="mb-1 block text-[9.5px] uppercase tracking-wider text-ink-500">
                Город / ПВЗ
              </label>
              <div className="flex gap-1.5">
                <input
                  className="field text-[11px]"
                  value={shopCityDraft}
                  onChange={(event) => setShopCityDraft(event.target.value)}
                  onBlur={commitShopCity}
                  onKeyDown={(event) => {
                    if (event.key === "Enter") {
                      event.preventDefault();
                      commitShopCity();
                    }
                  }}
                  placeholder="Тольятти"
                />
                <button
                  type="button"
                  className="btn h-[34px] px-2"
                  onClick={commitShopCity}
                  title="Сохранить город / ПВЗ"
                >
                  <Save size={12} />
                </button>
              </div>
            </div>

            <button
              type="button"
              className="btn w-full justify-center py-1.5 text-[10px]"
              onClick={() => void openBrowserProfile()}
              disabled={browserOpening}
              title="Видимое окно Chromium с профилем ./crawl4ai_profile: капча, город/ПВЗ, аккаунты"
            >
              {browserOpening ? (
                <Loader2 size={12} className="spin" />
              ) : (
                <span aria-hidden>🌐</span>
              )}
              Профиль браузера (Город / Аккаунты)
            </button>

            <div className="rounded-lg border border-white/[0.07] bg-white/[0.018] px-2.5 py-2 text-[9px] leading-relaxed text-ink-500">
              Карточки товаров с ценой, бейджем продавца и рейтингом появляются над
              ответом при веб-поиске: точная модель + признаки без бренда +
              независимые обзоры; при «нет в наличии» — соседние конфигурации и
              аналоги (План Б). В режиме «Выкл» витрина отключена даже при
              включённом веб-поиске. Если сайт запросил капчу — на карточках
              появится кнопка открытия профиля браузера: тот же постоянный
              профиль, что и у фонового Crawl4AI (./crawl4ai_profile).
            </div>
          </div>
        </Section>

        <Section title="Выполнение кода (Python)" icon={<Terminal size={12} />}>
          <div className="space-y-2.5">
            <div className="flex items-center gap-3 rounded-lg border border-white/[0.07] bg-white/[0.018] px-2.5 py-2">
              <div className="min-w-0 flex-1">
                <div className="flex items-center gap-1.5 text-[10.5px] text-ink-200">
                  <Terminal size={11} className="text-emerald-300" />
                  Python-песочница
                </div>
                <div className="mt-0.5 text-[9px] text-ink-500">
                  Код из ответов модели выполняется в изолированном контейнере: stdout, stderr,
                  графики matplotlib и файлы на скачивание.
                </div>
              </div>
            </div>

            <div>
              <label className="mb-1 block text-[9.5px] uppercase tracking-wider text-ink-500">
                Режим
              </label>
              <div className="flex flex-wrap gap-1">
                {PYTHON_MODE_OPTIONS.map((option) => (
                  <button
                    key={option.value}
                    type="button"
                    title={option.hint}
                    className={clsx("chip py-0.5 text-[9.5px]", {
                      "border-emerald-300/40 bg-emerald-400/10 text-emerald-200":
                        pythonMode === option.value,
                    })}
                    onClick={() => setPythonMode(option.value)}
                  >
                    {option.label}
                  </button>
                ))}
              </div>
            </div>

            {/* Шаг 8.1: рабочая папка ПК — Python выполняет скрипты прямо в ней */}
            <div className="rounded-lg border border-white/[0.07] bg-white/[0.018] px-2.5 py-2">
              <div className="flex items-center gap-1.5 text-[10.5px] text-ink-200">
                <FolderOpen size={11} className={workspace ? "text-amber-300" : "text-ink-500"} />
                Рабочая папка ПК
                {workspaceLoading && <Loader2 size={10} className="ml-auto animate-spin text-ink-500" />}
              </div>
              {workspace ? (
                <>
                  <div
                    className="mt-1 truncate font-mono text-[9px] text-amber-200/90"
                    title={workspace.dir}
                  >
                    {workspace.dir}
                  </div>
                  <div className="mt-0.5 text-[9px] text-ink-500">
                    {workspace.exists
                      ? `Файлов: ${workspace.fileCount} · бэкапов: ${workspace.backupCount} · изменения без копий`
                      : "Папка недоступна — проверьте, что она существует"}
                  </div>
                </>
              ) : (
                <div className="mt-0.5 text-[9px] text-ink-500">
                  Не привязана. По умолчанию код выполняется во временной песочнице чата.
                </div>
              )}
              <div className="mt-1.5 flex flex-wrap gap-1">
                <button
                  type="button"
                  className="chip py-0.5 text-[9.5px]"
                  onClick={() => setFolderBrowserOpen(true)}
                  disabled={workspaceLoading}
                >
                  Выбрать папку…
                </button>
                <button
                  type="button"
                  className="chip py-0.5 text-[9.5px]"
                  title={
                    workspace?.exists
                      ? `Загрузить в ${workspace.dir}`
                      : "Загрузить во временную папку сессии (рабочая папка не привязана)"
                  }
                  onClick={() => uploadInputRef.current?.click()}
                  disabled={uploadingFiles}
                >
                  {uploadingFiles ? (
                    <Loader2 size={10} className="spin" />
                  ) : (
                    <Upload size={10} />
                  )}
                  Загрузить файлы с устройства
                </button>
                <input
                  ref={uploadInputRef}
                  type="file"
                  multiple
                  className="hidden"
                  onChange={(event) => void handleUploadFiles(event.target.files)}
                />
                <button
                  type="button"
                  className="chip py-0.5 text-[9.5px]"
                  title="Загрузить целую папку с устройства: она станет рабочей папкой чата (node_modules/.venv/.git/__pycache__/dist пропускаются)"
                  onClick={() => folderInputRef.current?.click()}
                  disabled={uploadingFolder}
                >
                  {uploadingFolder ? (
                    <Loader2 size={10} className="spin" />
                  ) : (
                    <Upload size={10} />
                  )}
                  Загрузить папку с устройства
                </button>
                <input
                  ref={folderInputRef}
                  type="file"
                  multiple
                  className="hidden"
                  {...({ webkitdirectory: "", directory: "" } as Record<string, string>)}
                  onChange={(event) => void handleUploadFolder(event.target.files)}
                />
                {workspace && (
                  <>
                    <button
                      type="button"
                      className="chip py-0.5 text-[9.5px]"
                      title="Скачать рабочую папку чата ZIP-архивом (без node_modules/.venv/.git/__pycache__)"
                      onClick={() => void handleDownloadWorkspace()}
                      disabled={downloadingWorkspace || !workspace.exists}
                    >
                      {downloadingWorkspace ? (
                        <Loader2 size={10} className="spin" />
                      ) : (
                        <Download size={10} />
                      )}
                      Скачать папку (ZIP)
                    </button>
                    <button
                      type="button"
                      className="chip py-0.5 text-[9.5px]"
                      title="Вернуть последнее содержимое из последней папки в .las_backup"
                      onClick={restoreWorkspaceBackup}
                    >
                      <RotateCcw size={10} />
                      Откатить бэкап{workspace.backupCount ? ` (${workspace.backupCount})` : ""}
                    </button>
                    <button
                      type="button"
                      className="chip py-0.5 text-[9.5px]"
                      onClick={detachWorkspace}
                    >
                      Отключить
                    </button>
                  </>
                )}
              </div>
            </div>
          </div>
        </Section>

        {/* Карточка «Сетевой доступ» видна ТОЛЬКО локальному ПК или
            доверенному устройству: гость (вошёл по PIN) не видит ни тумблер
            сети, ни смену PIN, ни список устройств. */}
        {canManageDevices ? (
        <Section title="Сетевой доступ (Tailscale / LAN)" icon={<Network size={12} />}>
          <div className="space-y-2.5">
            <div className="flex items-center gap-3 rounded-lg border border-white/[0.07] bg-white/[0.018] px-2.5 py-2">
              <div className="min-w-0 flex-1">
                <div className="flex items-center gap-1.5 text-[10.5px] text-ink-200">
                  <Network size={11} className={networkEnabled ? "text-accent-300" : "text-ink-500"} />
                  Разрешить вход по сети (0.0.0.0:8000)
                  {networkSaving && <Loader2 size={10} className="ml-auto animate-spin text-ink-500" />}
                </div>
                <div className="mt-0.5 text-[9px] text-ink-500">
                  Вход с телефона / ноутбука по Tailscale или LAN. Изменение хоста применится
                  после перезапуска сервера.
                </div>
              </div>
              <button
                type="button"
                className="toggle"
                data-on={networkEnabled}
                onClick={() => void toggleNetworkAccess()}
                disabled={networkSaving}
                role="switch"
                aria-checked={networkEnabled}
              />
            </div>

            <div>
              <label className="mb-1 flex items-center gap-1 text-[9.5px] uppercase tracking-wider text-ink-500">
                <Lock size={10} />
                PIN-код (4–8 символов)
                {hasNetworkPin ? <span className="text-emerald-300/80">· задан</span> : null}
              </label>
              <div className="flex gap-1.5">
                <input
                  type="password"
                  className="field font-mono text-[11px]"
                  value={pinDraft}
                  onChange={(event) => setPinDraft(event.target.value)}
                  onKeyDown={(event) => {
                    if (event.key === "Enter") {
                      event.preventDefault();
                      void saveNetworkPin();
                    }
                  }}
                  maxLength={8}
                  placeholder={hasNetworkPin ? "•••••••• (заменить)" : "PIN для входа по сети"}
                  autoComplete="off"
                  spellCheck={false}
                />
                <button
                  type="button"
                  className="btn h-[34px] px-2"
                  onClick={() => void saveNetworkPin()}
                  disabled={!pinDraft.trim() || pinSaving}
                  title="Сохранить PIN"
                >
                  {pinSaving ? <Loader2 size={12} className="spin" /> : <Save size={12} />}
                </button>
                {hasNetworkPin ? (
                  <button
                    type="button"
                    className="btn h-[34px] px-2 text-rose-300/90"
                    onClick={() => void clearNetworkPin()}
                    disabled={pinSaving}
                    title="Удалить PIN"
                  >
                    <X size={12} />
                  </button>
                ) : null}
              </div>
              <div className="mt-1 text-[9px] text-ink-600">
                Внешние устройства введут PIN на экране входа; локальный ПК (127.0.0.1)
                работает без него. Смена PIN сбрасывает сессии всех устройств (pinEpoch).
              </div>
            </div>

            {/* Журнал устройств: доверять можно только с локального ПК или
                доверенного устройства (иначе любой гость мог бы снять доверие). */}
            <div>
              <div className="mb-1 flex items-center gap-1 text-[9.5px] uppercase tracking-wider text-ink-500">
                <Network size={10} />
                Устройства
                {devicesLoading ? <Loader2 size={10} className="ml-auto animate-spin text-ink-500" /> : null}
                {canManageDevices ? (
                  <button
                    type="button"
                    className="icon-btn ml-auto h-5 w-5"
                    onClick={() => void refreshDevices()}
                    disabled={devicesLoading}
                    title="Обновить список устройств"
                  >
                    <RefreshCw size={10} className={devicesLoading ? "spin" : undefined} />
                  </button>
                ) : null}
              </div>
              {devices.length === 0 ? (
                <div className="rounded-lg border border-white/[0.07] bg-white/[0.018] px-2.5 py-2 text-[9px] text-ink-500">
                  Устройства появятся здесь после первого входа по сети.
                </div>
              ) : (
                <ul className="space-y-1">
                  {devices.map((device) => (
                    <li
                      key={device.deviceId}
                      className="flex items-center gap-2 rounded-lg border border-white/[0.07] bg-white/[0.018] px-2.5 py-1.5"
                    >
                      <div className="min-w-0 flex-1">
                        <div className="flex items-center gap-1.5 text-[10px] text-ink-200">
                          <span className="truncate" title={device.userAgent}>
                            {friendlyDeviceName(device)}
                          </span>
                          {device.trusted ? (
                            <span className="flex-none rounded bg-emerald-400/10 px-1 text-[8.5px] text-emerald-300/90">
                              доверенное
                            </span>
                          ) : null}
                          {device.isCurrent ? (
                            <span className="flex-none rounded bg-accent-400/10 px-1 text-[8.5px] text-accent-300/90">
                              этот ПК
                            </span>
                          ) : null}
                        </div>
                        <div className="mt-0.5 truncate font-mono text-[8.5px] text-ink-600" title={`${device.ip} · ${device.userAgent}`}>
                          {device.ip} · вход {new Date(device.lastLogin).toLocaleString("ru-RU")}
                        </div>
                      </div>
                      {canManageDevices && !device.isLocal ? (
                        <button
                          type="button"
                          className={clsx("chip flex-none py-0.5 text-[9px]", {
                            "border-emerald-300/40 bg-emerald-400/10 text-emerald-200": device.trusted,
                          })}
                          onClick={() => void toggleDeviceTrust(device)}
                          disabled={deviceActionId === device.deviceId}
                          title={
                            device.trusted
                              ? "Забрать доверие: устройство больше не сможет менять PIN"
                              : "Доверять: разрешить смену PIN и сброс сессий"
                          }
                        >
                          {deviceActionId === device.deviceId ? (
                            <Loader2 size={9} className="spin" />
                          ) : (
                            <KeyRound size={9} />
                          )}
                          {device.trusted ? "Отозвать" : "Доверять"}
                        </button>
                      ) : null}
                      {/* Удаление: строго не текущее устройство (по deviceId),
                          а не «не локальный» — старые дубли 127.0.0.1 с другим
                          deviceId получают isCurrent=false и удаляются корзиной. */}
                      {canManageDevices && !device.isCurrent ? (
                        <button
                          type="button"
                          className="icon-btn h-6 w-6 flex-none text-ink-500 hover:!text-rose-300"
                          onClick={() => void deleteDevice(device)}
                          disabled={deviceActionId === device.deviceId}
                          title="Удалить запись из журнала (старые дубли)"
                        >
                          {deviceActionId === device.deviceId ? (
                            <Loader2 size={11} className="spin" />
                          ) : (
                            <Trash2 size={11} />
                          )}
                        </button>
                      ) : null}
                    </li>
                  ))}
                </ul>
              )}
              {!canManageDevices ? (
                <div className="mt-1 text-[9px] text-ink-600">
                  Доверять устройства можно только с локального ПК или доверенного устройства.
                </div>
              ) : null}
            </div>

            {/* CLI-агент (Харнес): пресет команды, кастомная команда и тумблер
                видимого терминала. Блок внутри админской секции — виден только
                локальному ПК / доверенному устройству. */}
            <div className="rounded-lg border border-white/[0.07] bg-white/[0.018] px-2.5 py-2">
              <div className="flex items-center gap-1.5 text-[10.5px] text-ink-200">
                <Terminal size={11} className="text-amber-300" />
                CLI-агент (Харнес)
                {harnessSaving ? (
                  <Loader2 size={10} className="ml-auto animate-spin text-ink-500" />
                ) : null}
              </div>
              <div className="mt-0.5 text-[9px] leading-relaxed text-ink-500">
                Команда запускается в рабочей папке чата. Оригинальные чаты
                Google AI Studio не затрагиваются.
              </div>

              <div className="mt-2">
                <label className="mb-1 block text-[9.5px] uppercase tracking-wider text-ink-500">
                  Пресет
                </label>
                <div className="flex flex-wrap gap-1">
                  {HARNESS_PRESET_OPTIONS.map((option) => (
                    <button
                      key={option.value}
                      type="button"
                      title={option.hint}
                      className={clsx("chip py-0.5 text-[9.5px]", {
                        "border-amber-300/45 bg-amber-400/15 text-amber-100":
                          harness?.harnessPreset === option.value,
                      })}
                      onClick={() => void saveHarness({ harnessPreset: option.value })}
                      disabled={harnessSaving}
                    >
                      {option.label}
                    </button>
                  ))}
                </div>
              </div>

              {harness?.harnessPreset === "custom" ? (
                <div className="mt-2">
                  <label className="mb-1 block text-[9.5px] uppercase tracking-wider text-ink-500">
                    Кастомная команда
                  </label>
                  <input
                    className="field font-mono text-[11px]"
                    value={harnessCmdDraft}
                    onChange={(event) => setHarnessCmdDraft(event.target.value)}
                    onBlur={commitHarnessCmd}
                    onKeyDown={(event) => {
                      if (event.key === "Enter") {
                        event.preventDefault();
                        event.currentTarget.blur();
                      }
                    }}
                    placeholder='opencode run "{prompt}"'
                    spellCheck={false}
                    disabled={harnessSaving}
                  />
                  <div className="mt-1 text-[9px] text-ink-600">
                    {"{prompt}"} заменяется текстом сообщения при запуске.
                  </div>
                </div>
              ) : null}

              <div className="mt-2 flex items-center gap-3 rounded-lg border border-white/[0.07] bg-white/[0.018] px-2.5 py-2">
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-1.5 text-[10.5px] text-ink-200">
                    <Terminal size={11} className="text-ink-400" />
                    Открывать окно терминала на ПК
                  </div>
                  <div className="mt-0.5 text-[9px] text-ink-500">
                    Команда выполнится в видимом окне PowerShell; вывод
                    дублируется в лог и читается в реальном времени.
                  </div>
                </div>
                <button
                  type="button"
                  className="toggle"
                  data-on={harness?.harnessShowTerminal ?? false}
                  onClick={() =>
                    void saveHarness({
                      harnessShowTerminal: !(harness?.harnessShowTerminal ?? false),
                    })
                  }
                  disabled={harnessSaving}
                  role="switch"
                  aria-checked={harness?.harnessShowTerminal ?? false}
                />
              </div>
            </div>
          </div>
        </Section>
        ) : null}

        <div className="px-3.5 py-3 text-[9px] leading-relaxed text-ink-600">
          Настройки применяются к текущему чату, сохраняются в{" "}
          <span className="font-mono">runSettings.localApi</span> и дублируются как глобальные
          значения по умолчанию. Мысли модели не отправляются в контекст. Лимит изображений на
          запрос — 12.
        </div>
      </div>

      <Modal
        open={instructionModalOpen}
        onClose={closeInstructionModal}
        icon={<Sparkles size={16} />}
        title="System Instructions"
        subtitle="Библиотека пресетов · в чат пишется только systemInstruction.text · автосохранение"
        size="full"
        bodyClassName="p-4"
        footer={
          <>
            <span className="mr-auto font-mono text-[11px] text-ink-400">
              {systemDraft.length.toLocaleString("ru-RU")} символов
              <span className="text-ink-600"> · изменения сохраняются автоматически</span>
            </span>
            <button type="button" className="btn btn-primary" onClick={closeInstructionModal}>
              Готово
            </button>
          </>
        }
      >
        <div className="mb-3 space-y-2">
          <div className="flex flex-wrap items-center gap-1.5">
            <select
              className="field min-w-[220px] flex-1 text-[11.5px]"
              value={selectedPresetId ?? ""}
              onChange={(event) => selectInstructionPreset(event.target.value)}
              disabled={presetsLoading}
              title="Выбрать сохранённый пресет System Instructions"
            >
              <option value="">+ Создать новую инструкцию</option>
              {presets.map((preset) => (
                <option key={preset.id} value={preset.id}>
                  {preset.title}
                </option>
              ))}
            </select>
            <button
              type="button"
              className="btn h-[34px] px-2.5 text-[11px]"
              onClick={() => void importInstructionPresets()}
              disabled={importingPresets}
              title="Найти системные инструкции в папке чатов и добавить отсутствующие"
            >
              {importingPresets ? (
                <Loader2 size={12} className="spin" />
              ) : (
                <Download size={12} />
              )}
              Импортировать из чатов
            </button>
          </div>

          <div className="flex items-center gap-1.5">
            <input
              className="field text-[12px]"
              value={presetTitle}
              onChange={(event) => {
                setPresetTitle(event.target.value);
                setPresetSaveState("idle");
              }}
              placeholder="Название пресета"
              spellCheck={false}
            />
            <button
              type="button"
              className="btn h-[34px] px-2 text-rose-300/90"
              onClick={() => void deleteInstructionPreset()}
              disabled={!selectedPresetId}
              title="Удалить выбранный пресет"
            >
              <Trash2 size={13} />
            </button>
          </div>

          <div className="flex flex-wrap items-center gap-2 text-[9.5px] leading-relaxed">
            {presetSaveState === "saving" ? (
              <span className="inline-flex items-center gap-1 text-ink-400">
                <Loader2 size={10} className="spin" /> Сохраняю…
              </span>
            ) : presetSaveState === "saved" ? (
              <span className="inline-flex items-center gap-1 text-emerald-300/90">
                <Check size={11} /> Сохранено
              </span>
            ) : presetSaveState === "error" ? (
              <span className="text-rose-300/90">Не удалось сохранить пресет</span>
            ) : (
              <span className="text-ink-500">
                Автосохранение названия и текста пресета
              </span>
            )}
            <span className="text-ink-600">
              {presetsLoading ? "Загружаю библиотеку…" : `${presets.length} пресетов`}
            </span>
            {presetError ? (
              <span className="truncate text-rose-300/90" title={presetError}>
                {presetError}
              </span>
            ) : null}
          </div>
        </div>

        <textarea
          autoFocus
          className="field h-[calc(70vh-250px)] min-h-[260px] w-full resize-none text-[13.5px] leading-relaxed"
          value={systemDraft}
          onChange={(event) => {
            setSystemDraft(event.target.value);
            setPresetSaveState("idle");
          }}
          placeholder="Системная инструкция для этого чата…"
          spellCheck={false}
        />
      </Modal>

      {/* Редактор пресета движка: создание («+ Пресет») и правка (карандаш).
          Команда запуска / команда остановки / имя процесса — для ЛЮБОГО
          пресета (▶/⏹ удалённый старт/стоп); название/URL/ключ — только у
          своих, у встроенных они фиксированы в коде. */}
      <Modal
        open={Boolean(presetModal)}
        onClose={() => setPresetModal(null)}
        icon={<Cpu size={16} />}
        title={presetModal?.mode === "edit" ? "Пресет движка" : "Новый пресет движка"}
        subtitle="Команды запуска/остановки и имя процесса нужны кнопкам ▶/⏹ — запуск и остановка движка с ноутбука или телефона"
        size="sm"
        footer={
          <>
            <button
              type="button"
              className="btn text-[10.5px]"
              onClick={() => setPresetModal(null)}
            >
              Отмена
            </button>
            <button
              type="button"
              className="btn btn-primary text-[10.5px]"
              onClick={savePresetModal}
            >
              <Save size={12} />
              Сохранить
            </button>
          </>
        }
      >
        {presetModal ? (
          <div className="space-y-2.5">
            <div>
              <label className="mb-1 block text-[9.5px] uppercase tracking-wider text-ink-500">
                Название
              </label>
              <input
                className="field text-[11px]"
                value={presetModal.label}
                onChange={(event) =>
                  setPresetModal((value) =>
                    value ? { ...value, label: event.target.value } : value,
                  )
                }
                placeholder="Например: Basalt ноутбук"
                spellCheck={false}
                disabled={presetModal.isBuiltin}
                autoFocus={presetModal.mode === "create"}
              />
            </div>
            <div>
              <label className="mb-1 block text-[9.5px] uppercase tracking-wider text-ink-500">
                Base URL
              </label>
              <input
                className="field font-mono text-[11px]"
                value={presetModal.baseUrl}
                onChange={(event) =>
                  setPresetModal((value) =>
                    value ? { ...value, baseUrl: event.target.value } : value,
                  )
                }
                placeholder="http://localhost:1234/v1"
                spellCheck={false}
                disabled={presetModal.isBuiltin}
              />
            </div>
            <div>
              <label className="mb-1 block text-[9.5px] uppercase tracking-wider text-ink-500">
                API Key
              </label>
              <input
                type="password"
                className="field font-mono text-[11px]"
                value={presetModal.apiKey}
                onChange={(event) =>
                  setPresetModal((value) =>
                    value ? { ...value, apiKey: event.target.value } : value,
                  )
                }
                placeholder="необязательно"
                autoComplete="off"
                spellCheck={false}
                disabled={presetModal.isBuiltin}
              />
            </div>
            <div>
              <label className="mb-1 block text-[9.5px] uppercase tracking-wider text-ink-500">
                Команда запуска
              </label>
              <input
                className="field font-mono text-[11px]"
                value={presetModal.startCommand}
                onChange={(event) =>
                  setPresetModal((value) =>
                    value ? { ...value, startCommand: event.target.value } : value,
                  )
                }
                placeholder="C:\Tools\Basalt\start_basalt.bat или lms server start --port 1234"
                spellCheck={false}
              />
              <div className="mt-1 text-[9px] leading-relaxed text-ink-600">
                Путь к .bat/.cmd или команда запуска. .bat/.cmd стартует через
                cmd.exe в новом окне консоли; живые логи движка (tok/s, прогресс
                загрузки) пишутся прямо в это окно. Команда переживает
                перезапуск сервера.
              </div>
            </div>
            <div>
              <label className="mb-1 block text-[9.5px] uppercase tracking-wider text-ink-500">
                Команда остановки
              </label>
              <input
                className="field font-mono text-[11px]"
                value={presetModal.stopCommand}
                onChange={(event) =>
                  setPresetModal((value) =>
                    value ? { ...value, stopCommand: event.target.value } : value,
                  )
                }
                placeholder="необязательно, например: lms unload --all"
                spellCheck={false}
              />
              <div className="mt-1 text-[9px] leading-relaxed text-ink-600">
                Мягкая CLI-остановка (таймаут 10 с): выполняется ПЕРЕД ⏹ и перед
                запуском другого движка. Если процесс всё ещё висит — добьётся
                taskkill /F /T /IM по имени процесса ниже.
              </div>
            </div>
            <div>
              <label className="mb-1 block text-[9.5px] uppercase tracking-wider text-ink-500">
                Имя процесса
              </label>
              <input
                className="field font-mono text-[11px]"
                value={presetModal.processName}
                onChange={(event) =>
                  setPresetModal((value) =>
                    value ? { ...value, processName: event.target.value } : value,
                  )
                }
                placeholder="basalt.exe"
                spellCheck={false}
              />
              <div className="mt-1 text-[9px] leading-relaxed text-ink-600">
                exe-имя для принудительной остановки (taskkill /F /T /IM) —
                срабатывает, если команда остановки пуста или процесс всё ещё
                висит после неё. Перед запуском предыдущий процесс с тем же
                именем останавливается.
              </div>
            </div>
            {presetModal.isBuiltin ? (
              <div className="rounded-lg border border-white/[0.07] bg-white/[0.018] px-2.5 py-2 text-[9px] leading-relaxed text-ink-500">
                Название, URL и ключ встроенного пресета фиксированы в коде —
                здесь редактируются только команды запуска/остановки и имя
                процесса.
              </div>
            ) : null}
          </div>
        ) : null}
      </Modal>

      <CompactionModal
        open={compactionModalOpen}
        onClose={() => setCompactionModalOpen(false)}
      />

      <FolderBrowserModal
        open={folderBrowserOpen}
        onClose={() => setFolderBrowserOpen(false)}
        onSelect={(dir) => void applyWorkspaceDir(dir)}
        initialPath={workspace?.dir ?? null}
      />
    </aside>
  );
}
