import {
  addEventListener,
  callable,
  definePlugin,
  removeEventListener,
  toaster,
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
const setGame = callable<[number, string, string, string], State>("set_game");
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
  none: { label: "EEVDF", sub: "стандарт", text: "Обычный планировщик ядра Linux. Максимальная совместимость." },
  lavd: { label: "LAVD", sub: "игровой", text: "Игровой планировщик Valve: держит отзывчивость при нагрузке." },
};
const PROFILE_INFO: Record<Profile, { label: string; sub: string; text: string }> = {
  valve: { label: "Valve", sub: "баланс", text: "Настройки Valve. Сбалансированно, бережёт батарею." },
  smooth: { label: "Плавный", sub: "без лагов", text: "Короткие кванты: звук и рендер реже ждут очереди." },
  performance: { label: "Максимум", sub: "все ядра", text: "Как «Плавный» + все ядра всегда активны. Больше расход." },
};
const MODES = Object.keys(MODE_INFO) as Mode[];
const PROFILES = Object.keys(PROFILE_INFO) as Profile[];

const describe = (m: Mode, p: Profile) => (m === "lavd" ? `LAVD · ${PROFILE_INFO[p].label}` : "EEVDF");

const resolve = (g: Game | undefined, s: State): [Mode, Profile] => [
  g && g.mode !== "system" ? g.mode : s.global,
  g && g.profile !== "system" ? g.profile : s.lavd_profile,
];

function runningGame(s: State): { appid: number; name: string } | null {
  const main = (Router as any)?.MainRunningApp;
  if (main?.appid) return { appid: Number(main.appid), name: main.display_name || `App ${main.appid}` };
  const last = s.running[s.running.length - 1];
  if (!last) return null;
  const ov = (window as any).appStore?.GetAppOverviewByAppID?.(last);
  return { appid: last, name: s.games[String(last)]?.name || ov?.display_name || `App ${last}` };
}

// ---------------------------------------------------------------- ui pieces
const ellipsis: CSSProperties = { whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" };

const Note = ({ children, color = MUTED }: { children: ReactNode; color?: string }) => (
  <div style={{ fontSize: 12, lineHeight: 1.4, color, padding: "6px 2px 0" }}>{children}</div>
);

const Caption = ({ children }: { children: ReactNode }) => (
  <div style={{ fontSize: 11, letterSpacing: 1, textTransform: "uppercase", color: MUTED, padding: "2px 2px 6px" }}>
    {children}
  </div>
);

/**
 * Touch-safe button. When a tap lands on a button that is partly off-screen,
 * Steam focuses it and scrolls it into view during the tap, so the browser
 * drops the click and the first tap "only scrolls". We treat a short touch
 * that did not move as a press ourselves (on pointerup, which is delivered to
 * the element the finger went down on even if it moved), and ignore the click
 * that may follow. Gamepad A / mouse still go through onClick.
 */
function TapButton(props: { onPress: () => void; style: CSSProperties; children: ReactNode }) {
  const down = useRef<{ x: number; y: number; t: number } | null>(null);
  const handledAt = useRef(0);
  return (
    <DialogButton
      style={{ ...props.style, padding: 0 }}
      onClick={() => {
        if (Date.now() - handledAt.current > 700) props.onPress();
      }}
    >
      <div
        style={{ padding: (props.style.padding as string) ?? "7px 4px", width: "100%", height: "100%", boxSizing: "border-box" }}
        onPointerDown={(e) => {
          down.current = e.pointerType === "touch" ? { x: e.clientX, y: e.clientY, t: Date.now() } : null;
        }}
        onPointerUp={(e) => {
          const d = down.current;
          down.current = null;
          if (!d || e.pointerType !== "touch") return;
          const moved = Math.hypot(e.clientX - d.x, e.clientY - d.y);
          if (moved < 14 && Date.now() - d.t < 800) {
            handledAt.current = Date.now();
            props.onPress();
          }
        }}
        onPointerCancel={() => (down.current = null)}
      >
        {props.children}
      </div>
    </DialogButton>
  );
}

function Segmented<T extends string>(props: {
  value: T;
  options: { value: T; label: string; sub: string }[];
  tint: (v: T) => string;
  onChange: (v: T) => void;
}) {
  return (
    <Focusable flow-children="horizontal" style={{ display: "flex", gap: 6, width: "100%" }}>
      {props.options.map((o) => {
        const sel = o.value === props.value;
        return (
          <TapButton
            key={o.value}
            onPress={() => !sel && props.onChange(o.value)}
            style={{
              flex: 1,
              minWidth: 0,
              padding: "7px 4px",
              borderRadius: 8,
              lineHeight: 1.2,
              background: sel ? props.tint(o.value) : undefined,
              color: sel ? "#fff" : undefined,
              boxShadow: sel ? "0 2px 10px rgba(0,0,0,0.35)" : undefined,
            }}
          >
            <div style={{ ...ellipsis, fontSize: 14, fontWeight: sel ? 800 : 500 }}>{o.label}</div>
            <div style={{ ...ellipsis, fontSize: 10, opacity: sel ? 0.9 : 0.55 }}>{o.sub}</div>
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
      (s.effective === "lavd" && s.active_profile !== null && s.active_profile !== s.effective_profile));
  const shownMode: Mode = restarting ? s.effective : s.active === "other" ? s.effective : s.active;
  const shownProfile = restarting ? s.effective_profile : s.active_profile ?? s.effective_profile;
  const from =
    s.source_appid != null
      ? `профиль игры «${s.games[String(s.source_appid)]?.name ?? s.source_appid}»`
      : "настройки по умолчанию";
  return (
    <div
      style={{
        width: "100%",
        boxSizing: "border-box",
        borderRadius: 12,
        padding: "10px 14px",
        background: GRADIENT[shownMode],
        color: "#fff",
        opacity: restarting ? 0.85 : 1,
      }}
    >
      <div style={{ fontSize: 11, opacity: 0.85 }}>{restarting ? "Переключение…" : "Сейчас работает"}</div>
      <div style={{ fontSize: 22, fontWeight: 800, lineHeight: 1.25 }}>{describe(shownMode, shownProfile)}</div>
      <div style={{ fontSize: 12, lineHeight: 1.35, opacity: 0.9 }}>
        {restarting ? (s.effective === "lavd" ? "LAVD запускается ~10 с, пока работает EEVDF" : "займёт пару секунд") : from}
      </div>
      {s.error && (
        <div style={{ marginTop: 6, fontSize: 11, background: "rgba(0,0,0,0.3)", borderRadius: 6, padding: "3px 8px" }}>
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

  const refresh = useCallback(async () => {
    if (busy.current) return;
    try {
      const st = await getState();
      if (!busy.current) setS(st);
    } catch (e) {
      console.error("[CPU Scheduler]", e);
    }
  }, []);

  useEffect(() => {
    refresh();
    const t = setInterval(refresh, 1500);
    return () => clearInterval(t);
  }, [refresh]);

  const act = async (optimistic: (p: State) => State, call: () => Promise<State>) => {
    setS((p) => (p ? optimistic(p) : p));
    busy.current++;
    try {
      const st = await call();
      if (busy.current === 1) setS(st);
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
          <Note>Загрузка…</Note>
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
          games: { ...st.games, [String(game.appid)]: { name: game.name, mode: m, profile: p, enabled: true } },
        }),
        () => setGame(game.appid, game.name, m, p),
      );
    } else {
      act((st) => ({ ...st, global: m, lavd_profile: p }), () => setSystem(m, p));
    }
  };

  // Off keeps the game's saved choice, on brings it back
  // (first time: starts from the current defaults).
  const togglePerGame = (on: boolean) => {
    if (!game) return;
    const key = String(game.appid);
    act(
      (st) => {
        const prev = st.games[key];
        const entry = prev
          ? { ...prev, enabled: on }
          : { name: game.name, mode: st.global, profile: st.lavd_profile, enabled: on };
        return { ...st, games: { ...st.games, [key]: entry } };
      },
      () => setGameEnabled(game.appid, game.name, on, s.global, s.lavd_profile),
    );
  };

  return (
    <>
      <PanelSection>
        <PanelSectionRow>
          <Status s={s} />
        </PanelSectionRow>
        {game && (
          <PanelSectionRow>
            <ToggleField
              label="Профиль для игры"
              description={game.name}
              checked={perGame}
              onChange={togglePerGame}
            />
          </PanelSectionRow>
        )}
      </PanelSection>

      <PanelSection title={perGame ? "Настройки игры" : "Настройки по умолчанию"}>
        <PanelSectionRow>
          <Caption>Планировщик</Caption>
          <Segmented<Mode>
            value={mode}
            options={MODES.map((m) => ({ value: m, label: MODE_INFO[m].label, sub: MODE_INFO[m].sub }))}
            tint={(m) => TINT[m]}
            onChange={(m) => save(m, profile)}
          />
          <Note>{MODE_INFO[mode].text}</Note>
        </PanelSectionRow>

        {mode === "lavd" && (
          <PanelSectionRow>
            <Caption>Профиль LAVD</Caption>
            <Segmented<Profile>
              value={profile}
              options={PROFILES.map((p) => ({ value: p, label: PROFILE_INFO[p].label, sub: PROFILE_INFO[p].sub }))}
              tint={() => TINT.lavd}
              onChange={(p) => save(mode, p)}
            />
            <Note>{PROFILE_INFO[profile].text}</Note>
            <Note>Смена профиля перезапускает LAVD (~10 с на EEVDF).</Note>
          </PanelSectionRow>
        )}

        <PanelSectionRow>
          <Note color={perGame ? GAME : MUTED}>
            {perGame
              ? `Только для этой игры. После выхода: ${describe(s.global, s.lavd_profile)}.`
              : game
                ? "Для всех игр без своего профиля."
                : "Для всех игр без своего профиля. Сохраняется после перезагрузки."}
          </Note>
        </PanelSectionRow>
      </PanelSection>
    </>
  );
}

// ---------------------------------------------------------------- plugin
export default definePlugin(() => {
  const listener = addEventListener<[Mode, Profile, string | null]>("scheduler_changed", (mode, profile, name) => {
    toaster.toast({
      title: `Планировщик: ${describe(mode, profile)}`,
      body: name ? `Профиль игры «${name}»` : "Настройки по умолчанию",
      icon: <FaMicrochip />,
      duration: 3000,
    });
  });

  return {
    name: "CPU Scheduler",
    titleView: <div className={staticClasses.Title}>Планировщик</div>,
    content: <Panel />,
    icon: <FaMicrochip />,
    onDismount() {
      removeEventListener("scheduler_changed", listener);
    },
  };
});
