import re
import time
import streamlit as st
from streamlit_local_storage import LocalStorage
from supabase import create_client
from core.consultant_agent import F1ConsultantAgent
from core.chart_builder import plot_telemetry_trace
from core.export_manager import export_to_docx, export_to_pdf
from core.database_manager import F1Database, F1TelemetryDatabase
from core.weekend_detector import detect_weekend_type, ensure_sessions_loaded, get_session_display_names, _get_event, _get_sessions
from core.config import PREDEFINED_ANALYSES, SUPABASE_URL, SUPABASE_PUBLISHABLE_KEY, APP_VERSION, DAILY_COST_LIMIT_USD
from core.gp_resolver import parse_gp_input, DEFAULT_YEAR, GPNotFoundError
from core.logger import get_logger

_log = get_logger(__name__)


# ── Cached DB helpers (evitan roundtrips repetidos dentro del mismo render) ───
@st.cache_data(ttl=300)
def _cached_session_id(year: int, event_name: str, session_type: str):
    return F1Database().get_session_id(year, event_name, session_type)

@st.cache_data(ttl=300)
def _cached_laps_data(session_id: int):
    return F1Database().get_laps_data(session_id)

@st.cache_data(ttl=300)
def _cached_has_telemetry(session_ids: tuple) -> bool:
    try:
        return F1TelemetryDatabase().has_telemetry_for_sessions(list(session_ids))
    except Exception:
        return True  # no mostrar el banner si Aiven falla

@st.cache_data(ttl=300)
def _cached_all_session_ids(year: int, gp: str) -> tuple:
    return tuple(F1Database().get_sessions_for_gp(year, gp).values())

@st.cache_data(ttl=300)
def _cached_session_map(year: int, gp: str) -> dict:
    return F1Database().get_sessions_for_gp(year, gp)


# ── Page config ───────────────────────────────────────────────────────────────
st.set_page_config(
    page_title="F1 Analyst Pro",
    page_icon="🏎️",
    layout="wide",
)

# ── Session state ─────────────────────────────────────────────────────────────
for key, default in [
    ("supabase_session", None),
    ("auth_error", None),
    ("session_expired", False),
    ("messages", []),
    ("gp_loaded", None),
    ("loading_gp", False),
    ("_pending_gp_name", None),
    ("_pending_gp_year", DEFAULT_YEAR),
    ("_pending_gp_input_raw", ""),
    ("weekend_type", None),
    ("agent", None),
    ("pending_prompt", None),
    ("load_status", None),
    ("load_error_gp", ""),
    ("load_error_year", DEFAULT_YEAR),
    ("sessions_available", []),
    ("year", DEFAULT_YEAR),
    ("compare_previous_year", False),
    ("pending_compare", False),
    ("sessions_load_summary", ""),
    ("sessions_db_status", {}),
    ("gp_input_raw", ""),
    ("gp_display", None),
    ("gp_notes", []),
    ("tel_chart", None),
    ("tel_ai_text", None),
    ("show_login", False),
    ("tel_warning_msg", None),
]:
    if key not in st.session_state:
        st.session_state[key] = default

# ── Auth gate ─────────────────────────────────────────────────────────────────
_sb = create_client(SUPABASE_URL, SUPABASE_PUBLISHABLE_KEY)
local_storage = LocalStorage()

# logged_out flag: limpiar localStorage y rerun antes de mostrar el form
if st.session_state.get("logged_out"):
    del st.session_state["logged_out"]
    local_storage.deleteItem("f1_session")
    st.rerun()

# Restaurar sesión desde localStorage si no está en session_state
if not st.session_state.supabase_session:
    try:
        _stored = local_storage.getItem("f1_session")
        if _stored and isinstance(_stored, dict):
            _at = _stored.get("access_token")
            _rt = _stored.get("refresh_token")
            if _at and _rt:
                _resp = _sb.auth.set_session(_at, _rt)
                if _resp.session:
                    st.session_state.supabase_session = _resp.session
    except Exception:
        _log.warning("No se pudo restaurar sesión desde localStorage")

if not st.session_state.supabase_session:
    if st.session_state.show_login:
        # ── Login split layout ─────────────────────────────────────────────────
        # Topbar con botón Volver
        _tb_back, _tb_brand = st.columns([1, 5])
        with _tb_back:
            if st.button("← Volver", key="login_back"):
                st.session_state.show_login = False
                st.rerun()
        with _tb_brand:
            st.markdown("""
            <div style="display:flex;align-items:center;gap:10px;padding:0.5rem 0;">
                <div style="width:30px;height:30px;background:#E24B4A;border-radius:6px;
                            display:inline-flex;align-items:center;justify-content:center;
                            font-size:12px;font-weight:700;color:white;">F1</div>
                <span style="font-size:1rem;font-weight:600;">F1 Analyst Pro</span>
            </div>
            """, unsafe_allow_html=True)

        st.markdown("<div style='height:1.5rem'></div>", unsafe_allow_html=True)

        _lcol, _rcol = st.columns([1, 1], gap="large")

        with _lcol:
            st.markdown("""
            <div style="padding:2rem 1rem 2rem 0;">
                <div style="font-size:11px;font-weight:700;letter-spacing:2px;
                            color:#E24B4A;text-transform:uppercase;margin-bottom:1rem;">
                    TELEMETRÍA · ESTRATEGIA · IA
                </div>
                <div style="font-size:1.9rem;font-weight:800;letter-spacing:-0.5px;
                            line-height:1.2;margin-bottom:1rem;">
                    Analizá datos de F1 en lenguaje natural
                </div>
                <div style="font-size:0.95rem;color:var(--color-text-secondary);
                            line-height:1.6;margin-bottom:1.8rem;">
                    Telemetría real de FastF1 con análisis técnico generado con IA.
                </div>
            </div>
            """, unsafe_allow_html=True)
            st.markdown("""
- 📡 **Telemetría de canal** — velocidad, acelerador y freno por metro de pista
- 🔁 **Comparación de vueltas** — dos pilotos o dos vueltas del mismo piloto
- 🏁 **Estrategia de carrera** — undercut, overcut y momentos clave automáticos
- 💬 **Preguntá en lenguaje natural** — sin código, sin exportar nada
""")

        with _rcol:
            st.markdown("""
            <div style="padding:2rem 0 0.5rem 0;">
                <div style="font-size:1.4rem;font-weight:700;margin-bottom:0.25rem;">Ingresar</div>
                <div style="font-size:0.85rem;color:var(--color-text-secondary);margin-bottom:1.5rem;">
                    Acceso por invitación
                </div>
            </div>
            """, unsafe_allow_html=True)

            if st.session_state.session_expired:
                st.warning("⏱️ Tu sesión expiró. Ingresá nuevamente para continuar.")

            with st.form("login_form"):
                email    = st.text_input("Email")
                password = st.text_input("Contraseña", type="password")
                submitted = st.form_submit_button("Iniciar sesión", width="stretch")

            if submitted:
                try:
                    resp = _sb.auth.sign_in_with_password({"email": email, "password": password})
                    st.session_state.supabase_session = resp.session
                    local_storage.setItem("f1_session", {
                        "access_token": resp.session.access_token,
                        "refresh_token": resp.session.refresh_token,
                    })
                    st.session_state.auth_error = None
                    st.session_state.session_expired = False
                    _log.info("login success | email=%s", email)
                    st.rerun()
                except Exception as e:
                    _log.warning("login failed | email=%s error=%s", email, e)
                    st.session_state.auth_error = str(e)
            if st.session_state.auth_error:
                st.error(f"❌ {st.session_state.auth_error}")
            st.markdown(
                '<div style="font-size:0.8rem;color:#666;margin-top:1rem;">'
                '¿No tenés acceso? <a href="https://forms.gle/XFmY2qJvCNrvNjPv7" target="_blank" '
                'style="color:#E24B4A;text-decoration:none;">Solicitalo acá →</a></div>',
                unsafe_allow_html=True,
            )

    else:
        # ── Landing page ───────────────────────────────────────────────────────
        st.markdown("""
        <style>
        .lp-topbar {
            display: flex; align-items: center; gap: 10px;
            padding: 1.2rem 0 2rem 0;
        }
        .lp-f1-badge {
            width: 36px; height: 36px; background: #E24B4A; border-radius: 8px;
            display: inline-flex; align-items: center; justify-content: center;
            font-size: 14px; font-weight: 700; color: white; flex-shrink: 0;
        }
        .lp-brand { font-size: 1.15rem; font-weight: 600; }
        .lp-hero { text-align: center; padding: 2.5rem 0 2rem 0; max-width: 680px; margin: 0 auto; }
        .lp-tag {
            display: inline-block; font-size: 11px; font-weight: 600; letter-spacing: 2px;
            color: #E24B4A; text-transform: uppercase; margin-bottom: 1rem;
        }
        .lp-title {
            font-size: 2.4rem; font-weight: 800; letter-spacing: -1px;
            line-height: 1.15; margin-bottom: 1rem;
        }
        .lp-subtitle {
            font-size: 1.05rem; color: var(--color-text-secondary);
            line-height: 1.6; margin-bottom: 2rem;
        }
.lp-chat-wrap {
            background: #111; border: 1px solid #222; border-radius: 12px;
            padding: 1.5rem; margin-top: 0;
        }
        .lp-chat-q {
            background: #1e1e1e; border-radius: 8px; padding: 0.7rem 1rem;
            font-size: 0.9rem; color: #ccc; margin-bottom: 1rem;
            border-left: 3px solid #E24B4A;
        }
        .lp-chat-a {
            font-size: 0.88rem; color: #aaa; line-height: 1.65;
        }
        .lp-verdict {
            display: inline-block; background: #1a3a1a; color: #4caf50;
            border: 1px solid #2a5a2a; border-radius: 6px;
            padding: 4px 10px; font-size: 0.8rem; font-weight: 700;
            letter-spacing: 0.5px; margin: 0.4rem 0;
        }
        .lp-features { padding: 1.5rem 0 2rem 0; }
        .lp-feature-icon { font-size: 1.6rem; margin-bottom: 0.5rem; }
        .lp-feature-title { font-weight: 700; margin-bottom: 0.3rem; font-size: 0.95rem; }
        .lp-feature-desc { font-size: 0.85rem; color: var(--color-text-secondary); line-height: 1.5; }
        .lp-footer {
            text-align: center; font-size: 0.75rem; color: #555;
            padding: 2rem 0 1rem 0; border-top: 1px solid #1e1e1e; margin-top: 1rem;
        }
        </style>
        """, unsafe_allow_html=True)

        # Topbar
        st.markdown("""
        <div class="lp-topbar">
            <div class="lp-f1-badge">F1</div>
            <span class="lp-brand">F1 Analyst Pro</span>
        </div>
        """, unsafe_allow_html=True)

        # Hero
        st.markdown("""
        <div class="lp-hero">
            <div class="lp-tag">Telemetría · Estrategia · IA</div>
            <div class="lp-title">Analizá datos de F1 en lenguaje natural</div>
            <div class="lp-subtitle">
                Telemetría real de FastF1, análisis de estrategia y narrativa técnica generada con IA.
            </div>
        </div>
        """, unsafe_allow_html=True)

        # Galería
        _g1, _g2 = st.columns(2)
        with _g1:
            st.image('docs/RUS-comparison.png')
        with _g2:
            st.image('docs/race-strategy.png')

        st.markdown("<div style='height:1rem'></div>", unsafe_allow_html=True)

        # Chat simulado (span completo)
        st.markdown("""
        <div class="lp-chat-wrap">
            <div class="lp-chat-q">¿El undercut de Hamilton sobre Hadjar funcionó en Monaco?</div>
            <div class="lp-chat-a">
                Hamilton entró a boxes en la vuelta 34 (VSC window), cubriendo a Hadjar que paró en la 36.
                La diferencia neta al salir fue de +6.0s a favor de Hamilton, con neumático medio fresco
                vs el duro de 18 vueltas de Hadjar.<br><br>
                <span class="lp-verdict">✅ UNDERCUT EXITOSO (+6.0s)</span><br><br>
                El timing fue clave: entrar bajo el VSC redujo el delta de pit de 22s a 14s, haciendo viable
                el undercut en un circuito donde normalmente es imposible adelantar en pista.
            </div>
        </div>
        """, unsafe_allow_html=True)

        st.markdown("<div style='height:1.5rem'></div>", unsafe_allow_html=True)

        # Video demo
        st.caption("Demo — 2 minutos")
        import streamlit.components.v1 as components
        components.html(
            '<div style="position: relative; padding-bottom: 56.25%; height: 0;">'
            '<iframe src="https://www.loom.com/embed/d746642f0e0e4de2bb33e3ae71272eaa" '
            'frameborder="0" webkitallowfullscreen mozallowfullscreen allowfullscreen '
            'style="position: absolute; top: 0; left: 0; width: 100%; height: 100%;"></iframe>'
            '</div>',
            height=700,
        )

        st.markdown("<div style='height:1rem'></div>", unsafe_allow_html=True)

        # Features
        _f1, _f2, _f3 = st.columns(3)
        with _f1:
            st.markdown("""
            <div class="lp-features">
                <div class="lp-feature-icon">📡</div>
                <div class="lp-feature-title">Telemetría de canal</div>
                <div class="lp-feature-desc">Velocidad, acelerador, freno y marcha vuelta a vuelta. Filtrá por zona del circuito.</div>
            </div>
            """, unsafe_allow_html=True)
        with _f2:
            st.markdown("""
            <div class="lp-features">
                <div class="lp-feature-icon">🔁</div>
                <div class="lp-feature-title">Comparación de vueltas</div>
                <div class="lp-feature-desc">Comparé dos pilotos o dos vueltas del mismo piloto en cualquier sesión.</div>
            </div>
            """, unsafe_allow_html=True)
        with _f3:
            st.markdown("""
            <div class="lp-features">
                <div class="lp-feature-icon">💬</div>
                <div class="lp-feature-title">Preguntá en lenguaje natural</div>
                <div class="lp-feature-desc">Sin SQL, sin código. Hacé preguntas en español y recibí análisis narrativo.</div>
            </div>
            """, unsafe_allow_html=True)

        # Botones
        _b1, _b2, _b3 = st.columns([2, 1, 2])
        with _b2:
            if st.button("Ingresar →", type="primary", use_container_width=True):
                st.session_state.show_login = True
                st.rerun()
        st.markdown(
            '<div style="text-align:center;margin-top:0.75rem;">'
            '<a href="https://github.com/luc45hn/f1-analyst-pro" target="_blank" '
            'style="font-size:0.85rem;color:#666;text-decoration:none;">'
            '⭐ Ver el repo en GitHub</a></div>',
            unsafe_allow_html=True,
        )

        # Footer
        st.markdown("""
        <div class="lp-footer">
            Datos provistos por FastF1 · Análisis con Claude Sonnet · github.com/luc45hn/f1-analyst-pro
        </div>
        """, unsafe_allow_html=True)

    st.stop()

# ── Sidebar ───────────────────────────────────────────────────────────────────
with st.sidebar:
    st.markdown("""
        <div style="padding: 0.5rem 0 1rem 0;">
            <div style="display:flex; align-items:center; gap:10px; margin-bottom:4px;">
                <div style="width:28px;height:28px;background:#E24B4A;border-radius:6px;display:flex;align-items:center;justify-content:center;font-size:11px;font-weight:600;color:white;flex-shrink:0;">F1</div>
                <span style="font-size:1.25rem; font-weight:700; letter-spacing:0.5px;">F1 Analyst Pro</span>
            </div>
            <div style="color:#888; font-size:0.78rem; padding-left:2px; letter-spacing:1px;">
                TEMPORADA {year}
            </div>
        </div>
        <hr style="border:none; border-top:1px solid #2a2a2a; margin:0 0 1rem 0;">
    """.format(year=st.session_state.year), unsafe_allow_html=True)

    gp_input = st.text_input("Gran Premio", placeholder="ej: Canada, Suzuka, Monaco...")
    st.markdown(
        '<div style="font-size: 11px; color: var(--color-text-tertiary); margin-bottom: 8px;">'
        'Escribí el nombre en español o inglés. Podés incluir el año: \'Canada 2025\''
        '</div>',
        unsafe_allow_html=True,
    )
    load_btn = st.button("Cargar GP", type="primary", width="stretch")

    if load_btn and gp_input.strip():
        gp_name, year = gp_input.strip(), DEFAULT_YEAR  # fallback para mensajes de error
        try:
            gp_name, year = parse_gp_input(gp_input)
            st.session_state._pending_gp_name = gp_name
            st.session_state._pending_gp_year = year
            st.session_state._pending_gp_input_raw = gp_input.strip()
            st.session_state.loading_gp = True
            st.rerun()
        except GPNotFoundError:
            _log.warning("GP not found | input=%r", gp_input)
            st.session_state.load_status = "not_found"
            st.session_state.load_error_gp = gp_name
            st.session_state.load_error_year = year
            st.session_state.gp_loaded = None
            st.session_state.gp_display = None
            st.session_state.year = DEFAULT_YEAR

    _ls = st.session_state.load_status
    if _ls in ("not_found", "no_data"):
        _eg = st.session_state.load_error_gp
        _ey = st.session_state.load_error_year
        st.error(
            f'❌ No se encontraron datos para "{_eg}" {_ey}. Verificá el nombre del GP — '
            'probá con el nombre completo en inglés (ej: "Canadian Grand Prix") '
            'o revisá si el evento ya ocurrió.'
        )
    elif _ls == "connection_error":
        st.error("❌ Error de conexión. Verificá tu conexión a internet e intentá nuevamente.")
    elif _ls == "error":
        st.error("❌ No se pudo cargar el GP. Verificá el nombre.")

    if st.session_state.gp_loaded:
        wtype = st.session_state.weekend_type
        badge = "🏃 Sprint" if wtype == "sprint" else "📅 Normal"
        st.success(f"✅ **{st.session_state.gp_display} {st.session_state.year}** — {st.session_state.sessions_load_summary} sesiones")
        _raw_name = re.sub(r'\b20\d{2}\b', '', st.session_state.gp_input_raw).strip()
        if _raw_name.lower() != st.session_state.gp_display.lower():
            st.caption(f"Nombre interpretado como: **{st.session_state.gp_display}**")
        st.caption(f"Formato: {badge}")
        st.divider()

        st.markdown(
            '<p style="color:#888;font-size:0.72rem;font-weight:600;letter-spacing:1px;margin:0 0 8px 2px;">ANÁLISIS RÁPIDOS</p>',
            unsafe_allow_html=True,
        )

        _categories = [
            ("GENERAL", [
                ("Resumen del fin de semana",          "Resumen del fin de semana"),
                ("Batalla entre compañeros de equipo", "Batalla entre compañeros de equipo"),
            ]),
            ("CLASIFICACIÓN", [
                ("Comparativa de clasificación", "Comparativa de clasificación"),
                ("Análisis por sectores",        "Análisis por sectores"),
            ]),
            ("CARRERA", [
                ("Ritmo de carrera por piloto", "Ritmo de carrera por piloto"),
                ("Degradación de neumáticos",   "Degradación de neumáticos"),
                ("Análisis de pit stops",       "Análisis de pit stops"),
                ("Undercut / Overcut",          "Undercut / Overcut"),
            ]),
        ]
        if st.session_state.weekend_type == "sprint":
            _categories.append(("SPRINT", [
                ("Análisis Sprint Race",                     "Análisis Sprint Race"),
                ("Comparativa SQ vs Q (ritmo una vuelta)",   "Comparativa SQ vs Q (ritmo una vuelta)"),
            ]))

        for cat_label, items in _categories:
            st.markdown(
                f'<p style="color:#555;font-size:0.68rem;font-weight:600;letter-spacing:1px;margin:10px 0 4px 2px;">{cat_label}</p>',
                unsafe_allow_html=True,
            )
            for btn_label, prompt in items:
                if st.button(btn_label, width="stretch", key=f"btn_{prompt}"):
                    st.session_state.pending_prompt = prompt
                    st.rerun()

        st.divider()
        if not st.session_state.compare_previous_year:
            if st.button("📅 Comparar con año anterior", width="stretch", key="btn_compare"):
                st.session_state.pending_compare = True
                st.rerun()
        else:
            st.caption(f"✅ Comparando {st.session_state.year - 1} vs {st.session_state.year}")

    st.markdown(
        '<hr style="border:none;border-top:1px solid #2a2a2a;margin:1.5rem 0 0.5rem 0;">',
        unsafe_allow_html=True,
    )
    _user_email = st.session_state.supabase_session.user.email
    st.markdown(
        f'<div style="color:#555;font-size:0.68rem;letter-spacing:0.5px;padding:0 2px 6px 2px;'
        f'white-space:nowrap;overflow:hidden;text-overflow:ellipsis;" title="{_user_email}">'
        f'👤 {_user_email}</div>',
        unsafe_allow_html=True,
    )
    try:
        from datetime import date as _date
        _cost_db = F1Database()
        _daily_cost = _cost_db.get_daily_cost(_user_email, _date.today())
        st.markdown(
            f'<div style="font-size:10px;color:var(--color-text-tertiary);margin-top:2px;padding:0 2px 4px 2px;">'
            f'Uso hoy: ${_daily_cost:.2f} / ${DAILY_COST_LIMIT_USD:.2f}</div>',
            unsafe_allow_html=True,
        )
    except Exception:
        pass
    st.markdown(
        f'<div style="font-size:10px;color:var(--color-text-tertiary);margin-top:4px;">v{APP_VERSION}</div>',
        unsafe_allow_html=True,
    )
    if st.button("Cerrar sesión", width="stretch", key="btn_logout"):
        _log.info("logout | email=%s", _user_email)
        try:
            _sb.auth.sign_out()
        except Exception:
            pass
        local_storage.deleteItem("f1_session")
        for k in list(st.session_state.keys()):
            del st.session_state[k]
        st.session_state["logged_out"] = True
        st.rerun()

# ── Main area ─────────────────────────────────────────────────────────────────
st.markdown("""
<style>
[data-testid="stChatMessageAvatarUser"],
[data-testid="stChatMessageAvatarAssistant"] {
    width: 24px !important;
    height: 24px !important;
    font-size: 12px !important;
    border-radius: 4px !important;
}
</style>
""", unsafe_allow_html=True)
if st.session_state.loading_gp:
    _loading_ph = st.empty()
    _gp_name = st.session_state._pending_gp_name
    _year    = st.session_state._pending_gp_year
    try:
        _n_sessions = len(_get_sessions(_gp_name, _year))
    except Exception:
        _n_sessions = 5
    _spinner_msg = (
        f"⏳ Descargando {_n_sessions} sesiones de {_gp_name}... "
        f"(puede tardar hasta {_n_sessions * 15}s la primera vez)"
    )
    with _loading_ph.container():
        with st.spinner(_spinner_msg):
            try:
                db = F1Database()
                _t0_load = time.time()
                ok, n_loaded, n_total = ensure_sessions_loaded(_gp_name, db, _year)
                if ok:
                    _log.info("GP loaded | gp=%s year=%d sessions=%d/%d elapsed=%.1fs",
                              _gp_name, _year, n_loaded, n_total, time.time() - _t0_load)
                    _official = _get_event(_year, _gp_name).get("EventName", "").strip() or _gp_name
                    st.session_state.gp_loaded            = _official
                    st.session_state.gp_display           = _official
                    st.session_state.gp_input_raw         = st.session_state._pending_gp_input_raw
                    st.session_state.year                 = _year
                    st.session_state.compare_previous_year = False
                    st.session_state.weekend_type         = detect_weekend_type(_gp_name, _year)
                    st.session_state.agent                = F1ConsultantAgent()
                    st.session_state.messages             = []
                    st.session_state.gp_notes             = []
                    st.session_state.load_status          = "ok"
                    st.session_state.sessions_available   = get_session_display_names(_gp_name, _year)
                    st.session_state.sessions_load_summary = f"{n_loaded} de {n_total}"
                    st.session_state.sessions_db_status   = {
                        code: db.session_exists(_year, _official, code)
                        for code, _ in st.session_state.sessions_available
                    }
                    # Reset telemetry selectors so they default to R on the new GP
                    for _k in ("tel_session", "tel_drv1", "tel_drv2",
                               "tel_lap1", "tel_lap_ref", "tel_lap_p2",
                               "tel_chart", "tel_warning_msg", "tel_ai_text"):
                        st.session_state.pop(_k, None)
                    st.session_state.loading_gp = False
                else:
                    st.session_state.load_status     = "no_data"
                    st.session_state.load_error_gp   = _gp_name
                    st.session_state.load_error_year = _year
                    st.session_state.gp_loaded       = None
                    st.session_state.gp_display      = None
                    st.session_state.year            = DEFAULT_YEAR
                    st.session_state.loading_gp      = False
            except (ConnectionError, TimeoutError, OSError):
                _log.exception("GP load connection error | gp=%r year=%d", _gp_name, _year)
                st.session_state.load_status  = "connection_error"
                st.session_state.gp_loaded    = None
                st.session_state.gp_display   = None
                st.session_state.year         = DEFAULT_YEAR
                st.session_state.loading_gp   = False
            except Exception:
                _log.exception("GP load failed | gp=%r year=%d", _gp_name, _year)
                st.session_state.load_status  = "error"
                st.session_state.gp_loaded    = None
                st.session_state.gp_display   = None
                st.session_state.year         = DEFAULT_YEAR
                st.session_state.loading_gp   = False
    st.rerun()
elif st.session_state.gp_loaded:
    wtype        = st.session_state.weekend_type
    format_codes = ["FP1", "SQ", "SS", "Q", "R"] if wtype == "sprint" else ["FP1", "FP2", "FP3", "Q", "R"]
    _db_status = st.session_state.sessions_db_status
    pills_html = ""
    for code in format_codes:
        if _db_status.get(code, False):
            pills_html += (
                f'<span style="background:#2D6A4F;color:#52B788;border:1px solid #3a8a65;'
                f'border-radius:4px;padding:2px 9px;font-size:0.7rem;font-weight:700;'
                f'letter-spacing:0.5px;">{code}</span>'
            )
        else:
            pills_html += (
                f'<span style="background:var(--color-background-secondary);'
                f'color:var(--color-text-tertiary);border:1px solid transparent;'
                f'border-radius:4px;padding:2px 9px;font-size:0.7rem;font-weight:700;'
                f'letter-spacing:0.5px;opacity:0.5;">{code}</span>'
            )
    format_badge = (
        '<span style="background:#2a1a0a;color:#fb923c;border:1px solid #4a2a0a;'
        'border-radius:4px;padding:2px 9px;font-size:0.7rem;font-weight:700;letter-spacing:1px;">SPRINT</span>'
        if wtype == "sprint" else
        '<span style="background:#0f1a2a;color:#60a5fa;border:1px solid #1a2e4a;'
        'border-radius:4px;padding:2px 9px;font-size:0.7rem;font-weight:700;letter-spacing:1px;">NORMAL</span>'
    )
    st.markdown(
        f'<div style="padding:1.25rem 0 1.25rem 0;border-bottom:1px solid #1e1e1e;margin-bottom:1.5rem;">'
        f'<div style="color:#555;font-size:0.68rem;font-weight:600;letter-spacing:2px;margin-bottom:6px;">GRAN PREMIO</div>'
        f'<div style="font-size:2rem;font-weight:800;line-height:1.1;margin-bottom:12px;">{st.session_state.gp_display} <span style="color:#333;font-size:1.1rem;font-weight:400;">{st.session_state.year}</span></div>'
        f'<div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">'
        f'{format_badge}'
        f'<span style="color:#2a2a2a;">|</span>'
        f'<div style="display:flex;gap:4px;">{pills_html}</div>'
        f'</div></div>',
        unsafe_allow_html=True,
    )

    _gp_label = st.session_state.gp_display or st.session_state.gp_loaded
    with st.expander("💡 ¿Cómo usar F1 Analyst Pro?", expanded=False):
        st.markdown("#### Ejemplos de preguntas")
        if wtype == "sprint":
            _q1 = f"¿Cómo le fue a [piloto] en la Sprint Qualifying en {_gp_label}?"
            _q4 = "Mostrame la telemetría de [piloto] en la Sprint Qualifying"
        else:
            _q1 = f"¿Cuál fue la pole y por cuánto en {_gp_label}?"
            _q4 = "Mostrame la telemetría de [piloto] en la clasificación"
        st.markdown(f"""
- {_q1}
- Comparame el ritmo de carrera de los dos [equipo]
- ¿Qué estrategia usaron los top 5 en carrera?
- {_q4}
""")
        st.markdown("#### Tips")
        st.markdown("""
- Usá nombres completos o códigos de 3 letras: ej. Colapinto o COL
- Para telemetría mencioná la sesión: telemetría de COL en la Sprint Qualifying
- Podés comparar con el año anterior usando el botón de abajo en el panel
- Podés agregar contexto escribiendo: "Nota: Mercedes trajo fondo plano nuevo a este GP"
""")
        st.markdown("#### Pestaña Telemetría")
        st.markdown("""
- Seleccioná piloto, sesión y vuelta para ver los canales de velocidad, acelerador, freno y marcha
- Comparación automática: elegí un segundo piloto o seleccioná comparar con vuelta anterior
- Podés filtrar una zona específica usando los metros del circuito (ej: entre 2000 y 2600m)
- Usá el botón Analizar con IA para obtener un análisis narrativo del gráfico
""")
        st.markdown("#### Capacidades")
        _col_yes, _col_no = st.columns(2)
        with _col_yes:
            st.markdown("""**✅ Puede hacer**
- Clasificación
- Carrera
- Estrategias
- Telemetría
- Comparativas entre años""")
        with _col_no:
            st.markdown("""**❌ No puede hacer**
- Datos en tiempo real
- Predicciones
- Info fuera de la sesión""")

else:
    st.markdown("""
        <div style="padding: 3rem 0 2rem 0; max-width: 700px;">
            <div style="font-size: 2.5rem; font-weight: 800; letter-spacing: -1px; margin-bottom: 0.75rem;">
                Bienvenido a F1 Analyst Pro
            </div>
            <div style="font-size: 1rem; color: var(--color-text-secondary); margin-bottom: 2rem; line-height: 1.6;">
                Tu asistente de análisis técnico de Fórmula 1. Analizá telemetría, ritmos de carrera,
                estrategias de pit stop y mucho más — en lenguaje natural.
            </div>
            <div style="font-size: 0.8rem; font-weight: 600; letter-spacing: 1.5px; color: #555; margin-bottom: 1rem;">
                EJEMPLOS DE PREGUNTAS
            </div>
            <ul style="list-style: none; padding: 0; margin: 0 0 2rem 0; display: flex; flex-direction: column; gap: 8px;">
                <li style="background: var(--color-background-secondary); border: 1px solid #222; border-radius: 8px; padding: 10px 14px; font-size: 0.88rem; color: var(--color-text-secondary);">
                    💬 &ldquo;¿Quién tuvo mejor ritmo en la carrera, Verstappen o Hamilton?&rdquo;
                </li>
                <li style="background: var(--color-background-secondary); border: 1px solid #222; border-radius: 8px; padding: 10px 14px; font-size: 0.88rem; color: var(--color-text-secondary);">
                    💬 &ldquo;Mostrá la comparativa de sectores en clasificación&rdquo;
                </li>
                <li style="background: var(--color-background-secondary); border: 1px solid #222; border-radius: 8px; padding: 10px 14px; font-size: 0.88rem; color: var(--color-text-secondary);">
                    💬 &ldquo;¿Cómo fue la degradación de neumáticos en el stint largo de Ferrari?&rdquo;
                </li>
                <li style="background: var(--color-background-secondary); border: 1px solid #222; border-radius: 8px; padding: 10px 14px; font-size: 0.88rem; color: var(--color-text-secondary);">
                    💬 &ldquo;¿Qué equipos ganaron posiciones con los pit stops?&rdquo;
                </li>
            </ul>
            <div style="background: #0f1a2a; border: 1px solid #1a2e4a; border-radius: 10px; padding: 14px 18px; display: flex; align-items: center; gap: 12px;">
                <div style="font-size: 1.4rem;">👈</div>
                <div style="font-size: 0.88rem; color: #60a5fa; line-height: 1.5;">
                    Escribí el nombre de un GP en el panel izquierdo y hacé click en <strong>Cargar GP</strong>
                </div>
            </div>
        </div>
    """, unsafe_allow_html=True)
    st.stop()

# Handle comparison data loading — before tabs, triggers rerun
if st.session_state.pending_compare:
    st.session_state.pending_compare = False
    gp_name = st.session_state.gp_loaded
    gp_display = st.session_state.gp_display or gp_name
    prev_year = st.session_state.year - 1
    db = F1Database()
    with st.spinner(f"⏳ Cargando datos de {gp_display} {prev_year}..."):
        ok, n_loaded, n_total = ensure_sessions_loaded(gp_name, db, prev_year)
    if ok:
        _log.info("compare activated | gp=%s prev_year=%d sessions=%d/%d",
                  gp_name, prev_year, n_loaded, n_total)
        st.session_state.compare_previous_year = True
        sys_msg = (
            f"Datos de **{gp_display} {prev_year}** cargados ({n_loaded} de {n_total} sesiones). "
            f"Podés preguntar comparativas entre {prev_year} y {st.session_state.year}."
        )
    else:
        sys_msg = f"No se encontraron datos de {gp_display} {prev_year} en FastF1."
    st.session_state.messages.append({"role": "system", "content": sys_msg})
    st.rerun()

# ── Tabs ──────────────────────────────────────────────────────────────────────
tab_chat, tab_telemetry = st.tabs(["💬 Chat", "📡 Telemetría"])

with tab_chat:
    # Render chat history
    _last_asst_idx = max(
        (j for j, m in enumerate(st.session_state.messages) if m["role"] == "assistant"),
        default=-1,
    )
    for i, msg in enumerate(st.session_state.messages):
        if msg["role"] == "system":
            st.markdown(
                f'<div style="text-align:center;color:#444;font-size:0.78rem;'
                f'padding:6px 12px;margin:4px 0;">— {msg["content"]} —</div>',
                unsafe_allow_html=True,
            )
        else:
            _avatar = "📊" if msg["role"] == "assistant" else "🎙️"
            with st.chat_message(msg["role"], avatar=_avatar):
                st.markdown(msg["content"])
                if msg["role"] == "assistant" and msg.get("chart") is not None:
                    st.plotly_chart(msg["chart"], width="stretch", key=f"chart_{i}")
                if msg["role"] == "assistant" and i == _last_asst_idx and st.session_state.gp_loaded:
                    _exp_msgs = []
                    if i > 0 and st.session_state.messages[i - 1]["role"] == "user":
                        _exp_msgs.append(st.session_state.messages[i - 1])
                    _exp_msgs.append(msg)
                    _gp_ex = st.session_state.gp_display or st.session_state.gp_loaded
                    _yr_ex = st.session_state.year
                    _fname = f"analisis_{_gp_ex.replace(' ', '_')}_{_yr_ex}"
                    with st.expander("🗂️ Descargar análisis", expanded=False):
                        _c1, _c2 = st.columns(2)
                        with _c1:
                            st.download_button("📄 DOCX",
                                data=export_to_docx(_exp_msgs, _gp_ex, _yr_ex),
                                file_name=f"{_fname}.docx",
                                mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                                key=f"exp_docx_{i}")
                        with _c2:
                            st.download_button("📄 PDF",
                                data=export_to_pdf(_exp_msgs, _gp_ex, _yr_ex),
                                file_name=f"{_fname}.pdf",
                                mime="application/pdf",
                                key=f"exp_pdf_{i}")

    # Resolve prompt source (sidebar button or chat input)
    prompt_to_send = None
    if st.session_state.pending_prompt:
        prompt_to_send = st.session_state.pending_prompt
        st.session_state.pending_prompt = None

    if chat_input := st.chat_input("Hacé una pregunta sobre el GP..."):
        prompt_to_send = chat_input

    # Process
    if prompt_to_send:
        _log.info("query | gp=%s prompt_len=%d", st.session_state.gp_loaded, len(prompt_to_send))
        st.session_state.messages.append({"role": "user", "content": prompt_to_send})
        with st.chat_message("user", avatar="🎙️"):
            st.markdown(prompt_to_send)

        if prompt_to_send.strip().lower().startswith("nota:"):
            _note_content = prompt_to_send.split(":", 1)[1].strip()
            if _note_content:
                st.session_state.gp_notes.append(_note_content)
            _sys_note = f"📝 Nota guardada: \"{_note_content}\". Se incluirá en las próximas consultas."
            st.session_state.messages.append({"role": "system", "content": _sys_note})
            st.rerun()
        with st.chat_message("assistant", avatar="📊"):
            try:
                _status = st.empty()
                _status.info("🔍 Analizando datos del GP...")
                def _update_status(msg):
                    _status.info(msg)
                with st.spinner("Procesando..."):
                    result = st.session_state.agent.send_message(
                        prompt_to_send,
                        st.session_state.gp_loaded,
                        st.session_state.year,
                        compare_previous_year=st.session_state.compare_previous_year,
                        user_email=_user_email,
                        on_status=_update_status,
                        gp_notes=st.session_state.gp_notes,
                    )
                _status.empty()
                st.markdown(result["text"])
                if result["chart"] is not None:
                    st.plotly_chart(result["chart"], width="stretch", key=f"chart_{len(st.session_state.messages)}")
                if st.session_state.gp_loaded:
                    _exp_new = [{"role": "user", "content": prompt_to_send},
                                 {"role": "assistant", "content": result["text"], "chart": result["chart"]}]
                    _gp_ex_n = st.session_state.gp_display or st.session_state.gp_loaded
                    _yr_ex_n = st.session_state.year
                    _fname_n = f"analisis_{_gp_ex_n.replace(' ', '_')}_{_yr_ex_n}"
                    _new_i   = len(st.session_state.messages)
                    with st.expander("🗂️ Descargar análisis", expanded=False):
                        _cn1, _cn2 = st.columns(2)
                        with _cn1:
                            st.download_button("📄 DOCX",
                                data=export_to_docx(_exp_new, _gp_ex_n, _yr_ex_n),
                                file_name=f"{_fname_n}.docx",
                                mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                                key=f"exp_docx_{_new_i}")
                        with _cn2:
                            st.download_button("📄 PDF",
                                data=export_to_pdf(_exp_new, _gp_ex_n, _yr_ex_n),
                                file_name=f"{_fname_n}.pdf",
                                mime="application/pdf",
                                key=f"exp_pdf_{_new_i}")
                st.session_state.messages.append({"role": "assistant", "content": result["text"], "chart": result["chart"]})
            except Exception as e:
                _is_overloaded = (
                    "529" in str(e) or "overloaded_error" in str(e).lower()
                    or (hasattr(e, "status_code") and e.status_code == 529)
                )
                _is_usage_limit = (
                    hasattr(e, "status_code") and e.status_code == 400
                    and "api usage limits" in str(e).lower()
                )
                if _is_overloaded:
                    error_msg = "⏳ El servicio está temporalmente saturado. Esperá unos segundos y volvé a intentar la misma pregunta."
                    st.warning(error_msg)
                elif _is_usage_limit:
                    error_msg = "⚠️ El servicio de análisis está temporalmente no disponible. Por favor intentá más tarde."
                    st.warning(error_msg)
                else:
                    error_msg = f"Error al procesar la consulta: {e}"
                    st.error(error_msg)
                st.session_state.messages.append({"role": "assistant", "content": error_msg})

with tab_telemetry:
    _gp  = st.session_state.gp_loaded
    _yr  = st.session_state.year

    _all_tel_sids = _cached_all_session_ids(_yr, _gp)
    _log.info("tab_telemetry | sids=%s gp=%s yr=%s", _all_tel_sids, _gp, _yr)
    if _all_tel_sids and not _cached_has_telemetry(_all_tel_sids):
        st.info(
            "Este GP no tiene telemetría precargada. "
            "Los gráficos se generarán en tiempo real con FastF1 (puede tardar unos segundos)."
        )

    # Drivers list — desde la primera sesión disponible con datos
    _sid_map = _cached_session_map(_yr, _gp)
    _sessions_with_data = {
        code for code, _ in st.session_state.sessions_available
        if st.session_state.sessions_db_status.get(code, False)
        and code in ("Q", "SQ", "R", "SS", "FP1", "FP2", "FP3")
    }
    # R first so it is the default when the user opens the tab
    _tel_avail = [
        code for code in ("R", "Q", "SS", "SQ", "FP1", "FP2", "FP3")
        if code in _sessions_with_data
    ]
    drivers_list = []
    for _pref in ("R", "Q", "SS", "SQ", "FP1", "FP2", "FP3"):
        _pref_sid = _sid_map.get(_pref)
        if _pref_sid:
            _pref_laps = _cached_laps_data(_pref_sid)
            drivers_list = sorted(_pref_laps["driver"].dropna().unique().tolist())
            break

    # ── Selectboxes reactivos (fuera del form) ────────────────────────────────
    _dc1, _dc2 = st.columns(2)
    with _dc1:
        drv1 = st.selectbox("Piloto 1", drivers_list or ["—"], key="tel_drv1")
    with _dc2:
        drv2 = st.selectbox(
            "Piloto 2 (opcional)",
            ["— comparar con vuelta anterior —"] + drivers_list,
            key="tel_drv2",
        )

    _sc1, _sc2, _sc3 = st.columns(3)
    with _sc1:
        sel_session = st.selectbox(
            "Sesión",
            _tel_avail or ["Q", "R", "FP1", "FP2", "FP3"],
            key="tel_session",
        )

    _compare_mode = drv2 == "— comparar con vuelta anterior —"

    # Lap options para el piloto 1 en la sesión seleccionada
    _sel_sid = _sid_map.get(sel_session)
    lap_options: list[str] = []
    if _sel_sid and drivers_list and drv1 != "—":
        _d1_laps = _cached_laps_data(_sel_sid)
        _d1_laps = _d1_laps[
            (_d1_laps["driver"] == drv1)
            & _d1_laps["lap_time"].notna()
            & (_d1_laps["lap_time"] <= 200)
        ].sort_values("lap_number")
        lap_options = [
            f"Vuelta {int(r['lap_number'])} — {r['lap_time']:.3f}s"
            for _, r in _d1_laps.iterrows()
        ]

    # Lap options para el piloto 2 (solo en modo dos pilotos distintos)
    lap_options_p2: list[str] = []
    if not _compare_mode and _sel_sid and drv2 not in ("—", "— comparar con vuelta anterior —"):
        _d2_laps = _cached_laps_data(_sel_sid)
        _d2_laps = _d2_laps[
            (_d2_laps["driver"] == drv2)
            & _d2_laps["lap_time"].notna()
            & (_d2_laps["lap_time"] <= 200)
        ].sort_values("lap_number")
        lap_options_p2 = [
            f"Vuelta {int(r['lap_number'])} — {r['lap_time']:.3f}s"
            for _, r in _d2_laps.iterrows()
        ]

    with _sc2:
        st.selectbox("Vuelta piloto 1", lap_options or ["(auto — más rápida)"], key="tel_lap1")
    with _sc3:
        if _compare_mode:
            st.selectbox("Vuelta referencia", ["Vuelta anterior (auto)"] + lap_options, key="tel_lap_ref")
        else:
            st.selectbox("Vuelta piloto 2", ["(auto — más rápida)"] + lap_options_p2, key="tel_lap_p2")

    # Parsear números de vuelta (reactivo — depende de selectboxes de arriba)
    def _parse_lap_num(s: str) -> int | None:
        _m = re.search(r'Vuelta\s+(\d+)', s or "")
        return int(_m.group(1)) if _m else None

    _lap1_str   = st.session_state.get("tel_lap1", "")
    _lapref_str = st.session_state.get("tel_lap_ref", "")
    _lap1_num   = _parse_lap_num(_lap1_str)
    if _lap1_num and _lapref_str == "Vuelta anterior (auto)":
        _lapref_num = _lap1_num - 1 if _lap1_num > 1 else None
    else:
        _lapref_num = _parse_lap_num(_lapref_str)
    _explicit_laps: list[int] | None = [n for n in [_lap1_num, _lapref_num] if n is not None] or None

    # Vuelta explícita del piloto 2 (modo dos pilotos distintos)
    _lap2_str = st.session_state.get("tel_lap_p2", "")
    _lap2_num: int | None = (
        None if not _lap2_str or _lap2_str == "(auto — más rápida)"
        else _parse_lap_num(_lap2_str)
    )

    # ── Form: canales + zona (sin rerun hasta submit) ─────────────────────────
    with st.form("telemetry_form"):
        st.markdown("**Canales**")
        _ch1, _ch2, _ch3, _ch4 = st.columns(4)
        with _ch1: ch_speed    = st.checkbox("Velocidad",  value=True, key="tel_ch_speed")
        with _ch2: ch_throttle = st.checkbox("Acelerador", value=True, key="tel_ch_throttle")
        with _ch3: ch_brake    = st.checkbox("Freno",      value=True, key="tel_ch_brake")
        with _ch4: ch_gear     = st.checkbox("Marcha",     value=True, key="tel_ch_gear")

        with st.expander("🔍 Zona de circuito (opcional)"):
            _z1, _z2 = st.columns(2)
            with _z1: zone_from = st.number_input("Desde (m)", 0, 10000, 0, 50, key="tel_zone_from")
            with _z2: zone_to   = st.number_input("Hasta (m)", 0, 10000, 0, 50, key="tel_zone_to")

        _tel_submitted = st.form_submit_button("📡 Generar gráfico", type="primary")

    _dist_min = float(zone_from) if zone_to > zone_from else None
    _dist_max = float(zone_to)   if zone_to > zone_from else None

    # ── Procesar submit ───────────────────────────────────────────────────────
    if _tel_submitted and drivers_list and drv1 != "—":
        _tel_drivers_call = [drv1] if _compare_mode else [drv1, drv2]
        _lap_nums_call    = _explicit_laps if _compare_mode else None
        _explicit_lap_p1  = _lap1_num if not _compare_mode else None
        _explicit_lap_p2  = _lap2_num if not _compare_mode else None
        # Si hay vueltas explícitas no hace falta el sentinel; si no, activar compare_laps_mode automático
        _qs_call = (
            None if (_compare_mode and _lap_nums_call)
            else ("Q3" if _compare_mode and sel_session == "Q"
                  else ("COMPARE" if _compare_mode else None))
        )
        _spinner_msg = (
            "📡 Cargando sesión..."
            if (_all_tel_sids and _cached_has_telemetry(_all_tel_sids))
            else "📡 Descargando telemetría de FastF1... (puede tardar ~10s)"
        )
        with st.spinner(_spinner_msg):
            _tel_fig = plot_telemetry_trace(
                None, _gp, _yr, _tel_drivers_call,
                sel_session, _qs_call, _dist_min, _dist_max, _lap_nums_call, _explicit_lap_p2, _explicit_lap_p1,
                db=F1Database(),
            )
        st.session_state.tel_ai_text = None
        if isinstance(_tel_fig, str):
            st.session_state.tel_chart = None
            st.session_state.tel_warning_msg = _tel_fig
        elif _tel_fig is None:
            _warn_drv  = ", ".join(_tel_drivers_call)
            _warn_sess = {"Q": "Qualifying", "R": "Carrera", "FP1": "Practice 1",
                          "FP2": "Practice 2", "FP3": "Practice 3",
                          "SQ": "Sprint Qualifying", "SS": "Sprint Race"}.get(sel_session, sel_session)
            st.session_state.tel_warning_msg = (
                f"No se encontraron datos de telemetría para **{_warn_drv}** en **{_warn_sess}**. "
                "Es posible que este piloto no haya participado en esta sesión — "
                "en FP1 puede haber un rookie sustituto por reglamento FIA."
            )
        else:
            st.session_state.tel_chart = _tel_fig
            st.session_state.tel_warning_msg = None
            # Log generación de gráfico de telemetría (sin costo LLM)
            _tel_drv_label = " vs ".join(_tel_drivers_call)
            _tel_lap_label = (
                f"Vueltas {_lap_nums_call[0]} vs {_lap_nums_call[1]}"
                if _compare_mode and _lap_nums_call and len(_lap_nums_call) == 2
                else f"Vuelta {_explicit_lap_p1} vs {_explicit_lap_p2}"
                if not _compare_mode and (_explicit_lap_p1 or _explicit_lap_p2)
                else "mejor vuelta"
            )
            _tel_query_str = f"[TELEMETRY] {_tel_drv_label} | {sel_session} | {_tel_lap_label}"
            try:
                F1Database().log_query(
                    user_email=_user_email, gp_name=_gp, year=_yr,
                    prompt=_tel_query_str,
                    intent={"source": "telemetry", "session": sel_session, "drivers": _tel_drivers_call},
                    has_chart=True, input_tokens=0, output_tokens=0,
                    cost_usd=0.0, elapsed_seconds=0.0,
                )
            except Exception:
                pass

    if st.session_state.get("tel_warning_msg"):
        st.warning(st.session_state.tel_warning_msg)

    # ── Mostrar gráfico ───────────────────────────────────────────────────────
    if st.session_state.tel_chart is not None:
        _fig = st.session_state.tel_chart
        # Aplicar visibilidad de canales (orden por entry: speed, throttle, brake, gear)
        _ch_visible = [ch_speed, ch_throttle, ch_brake, ch_gear]
        for _tidx, _trace in enumerate(_fig.data):
            _trace.visible = _ch_visible[_tidx % 4]
        st.plotly_chart(_fig, width='stretch', key="tel_plotly_chart")

        # ── Analizar con IA ───────────────────────────────────────────────────
        if st.button("🤖 Analizar con IA ↗", key="tel_ai_btn"):
            _is_compare = st.session_state.get("tel_drv2") == "— comparar con vuelta anterior —"
            _drv_label  = drv1 if _is_compare else f"{drv1} vs {st.session_state.get('tel_drv2', '')}"
            # Nombres de sesión legibles
            _SESSION_DISPLAY = {
                "Q": "Qualifying", "R": "Race (carrera)",
                "FP1": "Practice 1 (FP1)", "FP2": "Practice 2 (FP2)", "FP3": "Practice 3 (FP3)",
                "SQ": "Sprint Qualifying (SQ)", "SS": "Sprint Race (SS)",
            }
            _sess_display = _SESSION_DISPLAY.get(sel_session, sel_session)
            # Extraer labels de vuelta desde los nombres de trazas del gráfico ya generado
            _fig_ref = st.session_state.tel_chart
            _lap_labels: list[str] = []
            if _fig_ref and _fig_ref.data:
                _seen_names: set[str] = set()
                for _t in _fig_ref.data:
                    if _t.name and _t.name not in _seen_names:
                        _seen_names.add(_t.name)
                        _lap_labels.append(_t.name)
            if len(_lap_labels) >= 2:
                _lap_desc = f"comparando {_lap_labels[0]} con {_lap_labels[1]}"
            elif _lap_labels:
                _lap_desc = f"vuelta {_lap_labels[0]}"
            else:
                _lap_desc = "las vueltas del gráfico"
            _zone_sfx = (
                f" Zona analizada: {st.session_state.get('tel_zone_label') or f'{int(zone_from)}-{int(zone_to)}m'}."
                if _dist_max else ""
            )
            _ai_prompt = (
                f"Analizá la telemetría de {_drv_label} en la sesión {sel_session} ({_sess_display}) "
                f"de {_gp} {_yr}, {_lap_desc}.{_zone_sfx} "
                f"Basate en el gráfico ya generado y los datos de la sesión {sel_session}. "
                f"Usá SOLO datos de la sesión {sel_session} — ignorá otras sesiones del fin de semana. "
                f"Analizá velocidad en frenadas, puntos de aceleración, presión de freno y secuencia de marchas. "
                f"Referenciá explícitamente las vueltas nombradas en el gráfico."
            )
            with st.spinner("🤖 Analizando con IA..."):
                _ai_res = st.session_state.agent.send_message(
                    _ai_prompt, _gp, _yr,
                    compare_previous_year=False,
                    user_email=_user_email,
                    on_status=lambda _: None,
                    gp_notes=st.session_state.gp_notes,
                )
            st.session_state.tel_ai_text = _ai_res["text"]

        if st.session_state.tel_ai_text:
            st.divider()
            st.markdown(st.session_state.tel_ai_text)
