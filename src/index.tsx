import {
  addEventListener,
  callable,
  definePlugin,
  removeEventListener,
  toaster,
  useQuickAccessVisible,
} from "@decky/api";
import {
  DialogButton,
  Focusable,
  PanelSection,
  PanelSectionRow,
  Router,
  staticClasses,
  ToggleField,
} from "@decky/ui";
import { CSSProperties, ReactNode, useCallback, useEffect, useRef, useState } from "react";
import { FaMicrochip } from "react-icons/fa";

// ---------------------------------------------------------------- backend
type Mode = "none" | "lavd";
type Profile = "valve" | "smooth" | "performance";
interface Game {
  name: string;
  mode: Mode | "system";
  profile: Profile | "system";
  enabled: boolean;
}
interface State {
  global: Mode;
  lavd_profile: Profile;
  games: Record<string, Game>;
  running: number[];
  active: Mode | "other";
  active_profile: Profile | null;
  effective: Mode;
  effective_profile: Profile;
  source_appid: number | null;
  switching: boolean;
  error: string;
}

const getState = callable<[], State>("get_state");
const setSystem = callable<[Mode, Profile], State>("set_system");
const setGame = callable<[number, string, Mode, Profile], State>("set_game");
const setGameEnabled = callable<[number, string, boolean, Mode, Profile], State>("set_game_enabled");

// ---------------------------------------------------------------- texts & colours
const MUTED = "#8b929a";
const GAME = "#f5a524";
const TINT: Record<Mode, string> = { none: "#2f81f7", lavd: "#a855f7" };
const GRADIENT: Record<Mode, string> = {
  none: "linear-gradient(135deg, #1f6feb, #0ea5a4)",
  lavd: "linear-gradient(135deg, #7c3aed, #db2777)",
};
const MODE_INFO: Record<Mode, { label: string; sub: string; text: string }> = {
  none: { label: "EEVDF", sub: "стандарт ядра", text: "Стандарт ядра Linux — максимальная совместимость." },
  lavd: { label: "LAVD", sub: "игровой Valve", text: "Игровой планировщик Valve." },
};
const PROFILE_INFO: Record<Profile, { label: string; sub: string; text: string }> = {
  valve: { label: "Valve", sub: "баланс", text: "Авто-управление ядрами и экономия батареи." },
  smooth: { label: "Плавный", sub: "без лагов", text: "Короткие кванты без буста — против лагов звука." },
  performance: { label: "Максимум", sub: "все ядра", text: "Короткие кванты + все ядра активны (выше расход)." },
};
const MODES = Object.keys(MODE_INFO) as Mode[];
const PROFILES = Object.keys(PROFILE_INFO) as Profile[];

const describe = (m: Mode, p: Profile) => (m === "lavd" ? `LAVD · ${PROFILE_INFO[p].label}` : "EEVDF");

const resolve = (g: Game | undefined, s: State): [Mode, Profile] => [
  g && g.mode !== "system" ? g.mode : s.global,
  g && g.profile !== "system" ? g.profile : s.lavd_profile,
];

function runningGame(s: State): { appid: number; name: string } | null {
  if (s.running.length === 0) return null;
  const ui = (Router as any) ?? (window as any).SteamUIStore;
  const win =
    ui?.ActiveWindowInstance ??
    ui?.GetFocusedWindowInstance?.() ??
    ui?.WindowStore?.GamepadUIMainWindowInstance;
  // Only expose per-game controls when QAM is opened inside the active game window (/apprunning),
  // not when browsing Library / Home / Settings while a game launches or runs in the background.
  const inGameWindow = win
    ? !!(win.BIsOverlayPath?.() || win.IsGamepadUIOverlayWindow?.())
    : typeof location !== "undefined" && location.pathname.startsWith("/routes/apprunning");
  if (!inGameWindow) return null;

  const main = ui?.MainRunningApp;
  const mainId = main?.appid ? Number(main.appid) : 0;
  if (!mainId || !s.running.includes(mainId)) return null;

  const ov = (window as any).appStore?.GetAppOverviewByAppID?.(mainId);
  const name = main?.display_name || ov?.display_name || s.games[String(mainId)]?.name || `App ${mainId}`;
  return { appid: mainId, name };
}

// ---------------------------------------------------------------- ui pieces
const ellipsis: CSSProperties = { whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" };

function TapButton(props: { onPress: () => void; style: CSSProperties; children: ReactNode }) {
  const down = useRef<{ x: number; y: number; t: number } | null>(null);
  const suppressClick = useRef(false);
  const clearTimer = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(
    () => () => {
      if (clearTimer.current) clearTimeout(clearTimer.current);
    },
    [],
  );

  return (
    <DialogButton
      style={props.style}
      onPointerDown={(e: any) => {
        if (e.pointerType === "mouse" && e.button !== 0) return;
        down.current = { x: e.clientX ?? 0, y: e.clientY ?? 0, t: Date.now() };
      }}
      onPointerUp={(e: any) => {
        const d = down.current;
        down.current = null;
        if (!d) return;
        const moved = Math.hypot((e.clientX ?? 0) - d.x, (e.clientY ?? 0) - d.y);
        if (moved < 14 && Date.now() - d.t < 800) {
          suppressClick.current = true;
          if (clearTimer.current) clearTimeout(clearTimer.current);
          clearTimer.current = setTimeout(() => {
            suppressClick.current = false;
          }, 300);
          props.onPress();
        }
      }}
      onPointerCancel={() => {
        down.current = null;
      }}
      onClick={() => {
        if (suppressClick.current) {
          suppressClick.current = false;
          if (clearTimer.current) clearTimeout(clearTimer.current);
          return;
        }
        props.onPress();
      }}
    >
      {props.children}
    </DialogButton>
  );
}

function Segmented<T extends string>(props: {
  value: T;
  options: { value: T; label: string; sub: string }[];
  tint: (v: T) => string;
  onChange: (v: T) => void;
}) {
  const compact = props.options.length > 2;
  return (
    <Focusable flow-children="horizontal" style={{ display: "flex", gap: 5, width: "100%" }}>
      {props.options.map((o) => {
        const sel = o.value === props.value;
        return (
          <TapButton
            key={o.value}
            onPress={() => !sel && props.onChange(o.value)}
            style={{
              flex: 1,
              minWidth: 0,
              padding: compact ? "5px 2px" : "5px 4px",
              borderRadius: 8,
              lineHeight: 1.15,
              background: sel ? props.tint(o.value) : undefined,
              color: sel ? "#fff" : undefined,
              boxShadow: sel ? "0 2px 8px rgba(0,0,0,0.3)" : undefined,
            }}
          >
            <div style={{ ...ellipsis, fontSize: compact ? 12.5 : 13.5, fontWeight: sel ? 700 : 500 }}>{o.label}</div>
            <div style={{ ...ellipsis, fontSize: 9.5, opacity: sel ? 0.9 : 0.6, marginTop: 1 }}>{o.sub}</div>
          </TapButton>
        );
      })}
    </Focusable>
  );
}

function Status({ s }: { s: State }) {
  const restarting =
    !s.error &&
    (s.switching ||
      s.active !== s.effective ||
      (s.effective === "lavd" && s.active_profile !== s.effective_profile));
  const bgMode: Mode = restarting ? s.effective : s.active === "lavd" ? "lavd" : "none";
  const title = restarting
    ? describe(s.effective, s.effective_profile)
    : s.active === "other"
      ? "sched_ext"
      : s.active === "lavd"
        ? s.active_profile
          ? describe("lavd", s.active_profile)
          : "LAVD · свой"
        : "EEVDF";
  const badge = restarting ? "запуск…" : s.source_appid != null ? "игра" : "система";
  const sub = restarting
    ? s.effective === "lavd"
      ? "Запуск ~10 с · пока работает EEVDF"
      : "Переключение займёт пару секунд"
    : s.source_appid != null
      ? `Вне игры: ${describe(s.global, s.lavd_profile)}`
      : "Сохраняется после перезагрузки";

  return (
    <div
      style={{
        width: "100%",
        boxSizing: "border-box",
        borderRadius: 12,
        padding: "11px 14px",
        background: GRADIENT[bgMode],
        color: "#fff",
        opacity: restarting ? 0.88 : 1,
      }}
    >
      <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8 }}>
        <span style={{ fontSize: 11, fontWeight: 500, opacity: 0.88 }}>
          {restarting ? "Переключение…" : "Сейчас работает"}
        </span>
        <span
          style={{
            flexShrink: 0,
            fontSize: 9.5,
            fontWeight: 700,
            letterSpacing: 0.6,
            textTransform: "uppercase",
            background: "rgba(0,0,0,0.28)",
            padding: "2px 7px",
            borderRadius: 999,
          }}
        >
          {badge}
        </span>
      </div>
      <div style={{ ...ellipsis, fontSize: 21, fontWeight: 800, lineHeight: 1.25, marginTop: 2 }}>{title}</div>
      <div style={{ fontSize: 12, lineHeight: 1.35, opacity: 0.92, marginTop: 2, overflowWrap: "anywhere" }}>{sub}</div>
      {s.error && (
        <div
          style={{
            marginTop: 6,
            fontSize: 11,
            lineHeight: 1.3,
            background: "rgba(0,0,0,0.3)",
            borderRadius: 6,
            padding: "3px 8px",
            overflowWrap: "anywhere",
          }}
        >
          ⚠ {s.error}
        </div>
      )}
    </div>
  );
}

// ---------------------------------------------------------------- panel
function Panel() {
  const [s, setS] = useState<State | null>(null);
  const busy = useRef(0);
  const seq = useRef(0);
  const visible = useQuickAccessVisible();

  const refresh = useCallback(async () => {
    if (busy.current) return;
    const id = seq.current;
    try {
      const st = await getState();
      if (!busy.current && id === seq.current) setS(st);
    } catch (e) {
      console.error("[CPU Scheduler]", e);
    }
  }, []);

  useEffect(() => {
    if (!visible) return;
    refresh();
    const t = setInterval(refresh, 1500);
    return () => clearInterval(t);
  }, [visible, refresh]);

  const act = async (optimistic: (p: State) => State, call: () => Promise<State>) => {
    const id = ++seq.current;
    setS((p) => (p ? optimistic(p) : p));
    busy.current++;
    try {
      const st = await call();
      if (id === seq.current) setS(st);
    } catch (e) {
      console.error("[CPU Scheduler]", e);
    } finally {
      busy.current--;
    }
  };

  if (!s) {
    return (
      <PanelSection>
        <PanelSectionRow>
          <div style={{ fontSize: 12, color: MUTED }}>Загрузка…</div>
        </PanelSectionRow>
      </PanelSection>
    );
  }

  const game = runningGame(s);
  const saved = game ? s.games[String(game.appid)] : undefined;
  const perGame = !!(game && saved?.enabled);
  const [mode, profile] = perGame ? resolve(saved, s) : [s.global, s.lavd_profile];

  const save = (m: Mode, p: Profile) => {
    if (perGame && game) {
      act(
        (st) => ({
          ...st,
          error: "",
          games: { ...st.games, [String(game.appid)]: { name: game.name, mode: m, profile: p, enabled: true } },
        }),
        () => setGame(game.appid, game.name, m, p),
      );
    } else {
      act((st) => ({ ...st, error: "", global: m, lavd_profile: p }), () => setSystem(m, p));
    }
  };

  const togglePerGame = (on: boolean) => {
    if (!game) return;
    const key = String(game.appid);
    act(
      (st) => {
        const prev = st.games[key];
        const entry = prev
          ? { ...prev, name: game.name, enabled: on }
          : { name: game.name, mode: st.global, profile: st.lavd_profile, enabled: on };
        return { ...st, error: "", games: { ...st.games, [key]: entry } };
      },
      () => setGameEnabled(game.appid, game.name, on, s.global, s.lavd_profile),
    );
  };

  const summary = mode === "lavd" ? PROFILE_INFO[profile].text : MODE_INFO.none.text;

  return (
    <PanelSection>
      <PanelSectionRow>
        <Status s={s} />
      </PanelSectionRow>

      {game && (
        <PanelSectionRow>
          <ToggleField
            label="Профиль игры"
            description={<div style={ellipsis}>{game.name}</div>}
            checked={perGame}
            onChange={togglePerGame}
          />
        </PanelSectionRow>
      )}

      <PanelSectionRow>
        <Focusable flow-children="column" style={{ width: "100%" }}>
          <div
            style={{
              display: "flex",
              justifyContent: "space-between",
              alignItems: "center",
              padding: "2px 2px 4px",
            }}
          >
            <span style={{ fontSize: 10.5, fontWeight: 700, letterSpacing: 0.8, textTransform: "uppercase", color: MUTED }}>
              Планировщик
            </span>
            <span style={{ fontSize: 10.5, fontWeight: 700, color: perGame ? GAME : MUTED }}>
              {perGame ? "● для игры" : "по умолчанию"}
            </span>
          </div>

          <Segmented<Mode>
            value={mode}
            options={MODES.map((m) => ({ value: m, label: MODE_INFO[m].label, sub: MODE_INFO[m].sub }))}
            tint={(m) => TINT[m]}
            onChange={(m) => save(m, profile)}
          />

          {mode === "lavd" && (
            <>
              <div
                style={{
                  display: "flex",
                  justifyContent: "space-between",
                  alignItems: "center",
                  padding: "7px 2px 4px",
                }}
              >
                <span
                  style={{ fontSize: 10.5, fontWeight: 700, letterSpacing: 0.8, textTransform: "uppercase", color: MUTED }}
                >
                  Профиль LAVD
                </span>
                <span style={{ fontSize: 10, color: MUTED }}>смена ~10 с</span>
              </div>

              <Segmented<Profile>
                value={profile}
                options={PROFILES.map((p) => ({ value: p, label: PROFILE_INFO[p].label, sub: PROFILE_INFO[p].sub }))}
                tint={() => TINT.lavd}
                onChange={(p) => save(mode, p)}
              />
            </>
          )}

          <div style={{ fontSize: 11, lineHeight: 1.3, color: MUTED, padding: "6px 2px 0" }}>{summary}</div>
        </Focusable>
      </PanelSectionRow>
    </PanelSection>
  );
}

// ---------------------------------------------------------------- plugin
export default definePlugin(() => {
  const listener = addEventListener<[Mode, Profile, string | null]>("scheduler_changed", (mode, profile, name) => {
    toaster.toast({
      title: `CPU Scheduler: ${describe(mode, profile)}`,
      body: name ? `Профиль игры «${name}»` : "Настройки по умолчанию",
      icon: <FaMicrochip />,
      duration: 3000,
    });
  });

  return {
    name: "CPU Scheduler",
    titleView: <div className={staticClasses.Title}>CPU Scheduler</div>,
    content: <Panel />,
    icon: <FaMicrochip />,
    onDismount() {
      removeEventListener("scheduler_changed", listener);
    },
  };
});
