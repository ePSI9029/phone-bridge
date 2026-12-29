import { ButtonItem, Focusable, ModalRoot, PanelSection, PanelSectionRow, ToggleField, showModal, staticClasses } from "@decky/ui";
import { addEventListener, callable, definePlugin, removeEventListener, toaster } from "@decky/api";
import { useEffect, useRef, useState } from "react";
import { FaMobileAlt } from "react-icons/fa";
import { QRCodeSVG } from "qrcode.react";

const RU = /^(ru|uk|be|kk)/i.test(navigator.language);
const tr = (ru: string, en: string) => (RU ? ru : en);
const ERRORS: Record<string, [string, string]> = {
  "no-network": ["Подключите Steam Deck к Wi-Fi", "Connect the Steam Deck to Wi-Fi"],
  "no-start": ["Сервер не запустился. Подробности в журнале Decky.", "The server did not start. See the Decky log."],
};

interface Status {
  enabled: boolean;
  https: boolean;
  by_name: boolean;
  error: string | null;
  address: string | null;
  url: string | null;
  device: string | null;
}

const getStatus = callable<[], Status>("get_status");
const setEnabled = callable<[boolean], Status>("set_enabled");
const setHttps = callable<[boolean], Status>("set_https");
const setByName = callable<[boolean], Status>("set_by_name");
const resetAccess = callable<[], Status>("reset_access");

function Content() {
  const [status, setStatus] = useState<Status | null>(null);
  const [busy, setBusy] = useState(false);
  const working = useRef(false);

  useEffect(() => {
    let alive = true;
    const load = async () => {
      if (working.current) return;
      try {
        const s = await getStatus();
        if (alive && !working.current) setStatus(s);
      } catch (e) {
        console.error("Phone Bridge", e);
      }
    };
    load();
    const timer = setInterval(load, 2000);
    return () => {
      alive = false;
      clearInterval(timer);
    };
  }, []);

  const run = async (action: () => Promise<Status>) => {
    working.current = true;
    setBusy(true);
    try {
      setStatus(await action());
    } catch (e) {
      toaster.toast({ title: "Phone Bridge", body: String(e) });
    } finally {
      working.current = false;
      setBusy(false);
    }
  };

  return (
    <>
      <PanelSection>
        <PanelSectionRow>
          <ToggleField
            label={tr("Связь с телефоном", "Phone connection")}
            checked={status?.enabled ?? false}
            disabled={busy || !status}
            onChange={(v: boolean) => run(() => setEnabled(v))}
          />
        </PanelSectionRow>
        {status?.error && <PanelSectionRow>{ERRORS[status.error] ? tr(...ERRORS[status.error]) : status.error}</PanelSectionRow>}
        {status?.url && (
          <PanelSectionRow>
            <div style={{ textAlign: "center", padding: "8px 0" }}>
              <div style={{ background: "#fff", padding: 12, borderRadius: 8, display: "inline-block", lineHeight: 0 }}>
                <QRCodeSVG value={status.url} size={200} level="M" />
              </div>
              <div style={{ marginTop: 8 }}>
                {status.device ? tr(`Подключено: ${status.device}`, `Connected: ${status.device}`) : tr("Наведите камеру телефона на код", "Point the phone camera at the code")}
              </div>
              <div style={{ fontSize: 12, opacity: 0.7 }}>{status.address}</div>
            </div>
          </PanelSectionRow>
        )}
      </PanelSection>
      <PanelSection title={tr("Адрес", "Address")}>
        <PanelSectionRow>
          <ToggleField
            label={tr("Постоянный адрес", "Permanent address")}
            description={tr("Не меняется вместе с IP. Выключите, если страница по QR-коду не открывается.", "Does not change with the IP address. Turn off if the page from the QR code does not open.")}
            checked={status?.by_name ?? true}
            disabled={busy || !status}
            onChange={(v: boolean) => run(() => setByName(v))}
          />
        </PanelSectionRow>
      </PanelSection>
      <PanelSection title={tr("Безопасность", "Security")}>
        <PanelSectionRow>
          <ToggleField
            label={tr("Шифрование (HTTPS)", "Encryption (HTTPS)")}
            description={tr("Браузер один раз предупредит о сертификате. Зато буфер телефона отправляется одной кнопкой.", "The browser warns about the certificate once. In return, the phone clipboard is sent with one button.")}
            checked={status?.https ?? false}
            disabled={busy || !status}
            onChange={(v: boolean) => run(() => setHttps(v))}
          />
        </PanelSectionRow>
        <PanelSectionRow>
          <ButtonItem
            layout="below"
            disabled={busy || !status}
            description={tr("Старый QR-код перестанет работать на всех телефонах.", "Disconnects all phones. They will need the new QR code.")}
            onClick={() => run(resetAccess)}
          >
            {tr("Сменить QR-код", "Change QR code")}
          </ButtonItem>
        </PanelSectionRow>
      </PanelSection>
    </>
  );
}

// Питание, игры и ссылки доступны только изнутри Steam: обычным программам система их не разрешает.
const steamReply = callable<[string, string], void>("steam_reply");
const live: { overview: any; brightness: number | null } = { overview: null, brightness: null };

function snapshot() {
  const o = live.overview;
  const id = o?.update_appid || 0;
  const app = id ? (window as any).appStore?.GetAppOverviewByAppID?.(id) : null;
  return {
    brightness: live.brightness,
    downloads: o && {
      active: id > 0,
      paused: !!o.paused,
      name: id ? app?.display_name ?? tr(`Приложение ${id}`, `App ${id}`) : null,
      percent: o.overall_percent_complete ?? 0,
      speed: o.update_network_bytes_per_second ?? 0,
      left: o.overall_estimated_time_remaining_sec ?? -1,
    },
  };
}

function watchSteam() {
  const subs: any[] = [];
  const add = (f: () => any) => {
    try {
      subs.push(f());
    } catch (e) {
      console.error("Phone Bridge", e);
    }
  };
  add(() => SteamClient.Downloads.RegisterForDownloadOverview((o: any) => (live.overview = o)));
  add(() => SteamClient.System.Display.RegisterForBrightnessChanges((b: any) => (live.brightness = b.flBrightness)));
  return () => subs.forEach((s) => s?.unregister?.());
}

// Заставка на время проверки кнопок: ловит нажатия, чтобы они ничего не запускали в Steam.
let shield: { Close: () => void } | null = null;
let shieldTimer: ReturnType<typeof setTimeout> | undefined;
const swallow = (e: any) => {
  e?.preventDefault?.();
  e?.stopPropagation?.();
};

function Shield() {
  return (
    <ModalRoot onCancel={() => {}} bDisableBackgroundDismiss bHideCloseIcon>
      <Focusable
        noFocusRing
        onActivate={() => {}}
        onButtonDown={swallow}
        onButtonUp={swallow}
        onGamepadDirection={swallow}
        onCancelButton={swallow}
        style={{ textAlign: "center", padding: "24px 0" }}
      >
        <div style={{ fontSize: 24, marginBottom: 10 }}>{tr("Проверка стиков и кнопок", "Stick and button test")}</div>
        <div>{tr("Смотрите на экран телефона. Кнопки сейчас ничего не запускают, кроме STEAM и «…»: их не нажимайте.", "Look at the phone screen. Buttons do nothing right now, except STEAM and “…”: do not press those.")}</div>
      </Focusable>
    </ModalRoot>
  );
}

function setShield(on: boolean) {
  clearTimeout(shieldTimer);
  if (!on) {
    shield?.Close();
    shield = null;
    return true;
  }
  // Сервер напоминает о себе каждые 4 секунды. Если он пропал, заставка закрывается сама.
  shieldTimer = setTimeout(() => setShield(false), 12000);
  if (shield) return true;
  const main = (window as any).SteamUIStore?.WindowStore?.GamepadUIMainWindowInstance;
  if (!main?.BrowserWindow) return false;
  main.MenuStore?.CloseSideMenus?.();
  shield = showModal(<Shield />, main.BrowserWindow) as any;
  return true;
}

function onSteam(action: string, arg: string) {
  try {
    if (action === "state") steamReply(arg, JSON.stringify(snapshot()));
    else if (action === "names") {
      const [ident, ids] = arg.split(":");
      const names: Record<string, string> = {};
      for (const id of ids.split(",")) {
        const name = (window as any).appStore?.GetAppOverviewByAppID?.(Number(id))?.display_name;
        if (name) names[id] = name;
      }
      steamReply(ident, JSON.stringify(names));
    }
    else if (action === "pad") {
      const [ident, what] = arg.split(":");
      const ok = setShield(what === "on");
      if (ident) steamReply(ident, JSON.stringify({ ok }));
    }
    else if (action === "terminate" && /^\d+$/.test(arg)) SteamClient.Apps.TerminateApp(arg, false);
    else if (action === "downloads") SteamClient.Downloads.EnableAllDownloads(arg === "resume");
    else if (action === "brightness") SteamClient.System.Display.SetBrightness(Math.min(1, Math.max(0.05, Number(arg) || 0.5)));
    else if (action === "url" && /^steam:\/\/(openurl\/https?:\/\/|rungameid\/\d+$|uninstall\/\d+$)/i.test(arg)) SteamClient.URL.ExecuteSteamURL(arg);
    else if (action === "suspend") SteamClient.System.SuspendPC();
    else if (action === "restart") SteamClient.System.RestartPC();
    else if (action === "shutdown") SteamClient.System.ShutdownPC();
  } catch (e) {
    toaster.toast({ title: "Phone Bridge", body: String(e) });
  }
}

export default definePlugin(() => {
  const unwatch = watchSteam();
  const steamListener = addEventListener<[string, string]>("steam", onSteam);
  const onUpload = addEventListener<[string]>("upload", (name) => {
    toaster.toast({ title: tr("Файл с телефона", "File from phone"), body: name });
  });
  return {
    name: "Phone Bridge",
    titleView: <div className={staticClasses.Title}>Phone Bridge</div>,
    content: <Content />,
    icon: <FaMobileAlt />,
    onDismount() {
      removeEventListener("upload", onUpload);
      removeEventListener("steam", steamListener);
      setShield(false);
      unwatch();
    },
  };
});
