(() => {
  const qs = (sel) => document.querySelector(sel);
  const TOKEN_STORAGE_KEY = "IRRI_AUTH_TOKEN";

  const translate = (key, fallback) => {
    if (typeof window.t == "function") {
      const translated = window.t(key);
      if (translated && translated !== key) return translated;
    }
    return fallback;
  };

  const loginOverlay = qs("#login-overlay");
  const uiWrapper = qs("#ui-wrapper");
  const loginForm = qs("#login-form");
  const emailInput = qs("#email");
  const passwordInput = qs("#password");
  const togglePassBtn = qs("#togglePass");
  const errorBox = qs("#errorBox");
  const submitBtn = qs("#submitBtn");
  const logoutBtn = qs("#btn-logout");
  const particlesCanvas = qs("#particles");
  const particlesCtx = particlesCanvas?.getContext?.("2d");

  function showLogin() {
    loginOverlay && (
      loginOverlay.classList.remove("hidden"),
      loginOverlay.setAttribute("aria-hidden", "false"),
      uiWrapper?.classList.add("ui-locked")
    );
    startParticles();
  }

  function hideLogin() {
    loginOverlay && (
      loginOverlay.classList.add("hidden"),
      loginOverlay.setAttribute("aria-hidden", "true"),
      uiWrapper?.classList.remove("ui-locked")
    );
    stopParticles();
  }

  function getToken() {
    return sessionStorage.getItem(TOKEN_STORAGE_KEY);
  }

  function setToken(token) {
    sessionStorage.setItem(TOKEN_STORAGE_KEY, token);
    scheduleSessionExpiry(token);
  }

  function clearToken() {
    sessionStorage.removeItem(TOKEN_STORAGE_KEY);
  }

  function logout(errorOrMessage = {}) {
    const message = typeof errorOrMessage == "string" ? errorOrMessage : errorOrMessage && errorOrMessage.message;
    clearSessionExpiryTimer();
    clearToken();
    showLogin();
    if (message) {
      showError(message);
      typeof window.mostrarMensagem == "function" && window.mostrarMensagem(message, "erro");
    }
  }

  function showError(message) {
    if (!errorBox) return;
    errorBox.textContent = message || translate("messages.errors.auth_generic", "Erro ao autenticar.");
    errorBox.classList.add("is-on");
    document.querySelector("#login-overlay .card")?.animate?.([
      { transform: "translateX(0)" },
      { transform: "translateX(-4px)" },
      { transform: "translateX(4px)" },
      { transform: "translateX(-2px)" },
      { transform: "translateX(0)" }
    ], {
      duration: 240,
      easing: "ease-out"
    });
  }

  function clearError() {
    errorBox && (errorBox.textContent = "", errorBox.classList.remove("is-on"));
  }

  function setSubmitLoading(isLoading) {
    if (!submitBtn) return;
    submitBtn.disabled = !!isLoading;
    const label = submitBtn.querySelector(".btn__text");
    label && (label.textContent = isLoading ? translate("ui.buttons.login_loading", "Entrando...") : translate("ui.buttons.login", "Entrar"));
  }

  let sessionExpiryTimer = null;

  function clearSessionExpiryTimer() {
    sessionExpiryTimer && (clearTimeout(sessionExpiryTimer), sessionExpiryTimer = null);
  }

  function decodeJwtExpiry(token) {
    if (!token) return null;
    const parts = token.split(".");
    if (parts.length < 2) return null;
    try {
      const base64 = parts[1].replace(/-/g, "+").replace(/_/g, "/");
      const padded = base64.padEnd(Math.ceil(base64.length / 4) * 4, "=");
      const json = atob(padded);
      const payload = JSON.parse(json);
      if (typeof payload.exp == "number") return payload.exp * 1000;
    } catch {}
    return null;
  }

  function scheduleSessionExpiry(token) {
    clearSessionExpiryTimer();
    const expiresAtMs = decodeJwtExpiry(token);
    if (!expiresAtMs) return true;

    const now = Date.now();
    const msUntilExpiry = expiresAtMs - now - 5000;
    const expiredMessage = () => translate("messages.errors.session_expired", "Sessão expirada. Faça login novamente.");

    if (msUntilExpiry <= 0) {
      logout(expiredMessage());
      return false;
    }

    sessionExpiryTimer = setTimeout(() => {
      logout(expiredMessage());
    }, msUntilExpiry);
    return true;
  }

  function setupPasswordToggle() {
    if (!togglePassBtn || !passwordInput) return;
    togglePassBtn.addEventListener("click", () => {
      const isPassword = passwordInput.type === "password";
      passwordInput.type = isPassword ? "text" : "password";
      const eyeIcon = togglePassBtn.querySelector(".icon-eye");
      const eyeOffIcon = togglePassBtn.querySelector(".icon-eye-off");
      if (eyeIcon && eyeOffIcon) {
        if (isPassword) {
          eyeIcon.style.display = "none";
          eyeOffIcon.style.display = "block";
        } else {
          eyeIcon.style.display = "block";
          eyeOffIcon.style.display = "none";
        }
      }
    });
  }

  function getBackendConfig() {
    const isLocal = window.location.hostname === "localhost" || window.location.hostname === "127.0.0.1";
    const backend = window.BACKEND_URL || (isLocal ? "http://localhost:8000" : "https://irricontrol-connect.onrender.com");
    const prefix = window.API_PREFIX || "/api/v1";
    return {
      backend: String(backend).replace(/\/+$/, ""),
      prefix: String(prefix).replace(/\/+$/, "")
    };
  }

  async function loginRequest(username, password) {
    const { backend, prefix } = getBackendConfig();
    const url = `${backend}${prefix}/auth/login`;
    const response = await fetch(url, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Accept: "application/json"
      },
      body: JSON.stringify({ username, password })
    });

    if (!response.ok) {
      let errorMessage = translate("messages.errors.invalid_password_status", "Erro {status}: senha inválida.").replace("{status}", response.status);
      try {
        const errorBody = await response.json();
        errorMessage = errorBody?.detail || errorBody?.message || errorMessage;
      } catch {
        try {
          const errorText = await response.text();
          errorText && (errorMessage = errorText);
        } catch {}
      }
      throw new Error(errorMessage);
    }

    const data = await response.json();
    if (!data?.access_token) throw new Error(translate("messages.errors.login_token_missing", "Login falhou: token ausente."));
    return data.access_token;
  }

  function setupLoginForm() {
    loginForm && loginForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      clearError();

      const username = (emailInput?.value || "").trim();
      const password = (passwordInput?.value || "").trim();
      if (!username || !password) {
        showError(translate("messages.errors.login_fill_fields", "Preencha usuário e senha."));
        return;
      }

      setSubmitLoading(true);
      try {
        const token = await loginRequest(username, password);
        setToken(token);
        const label = submitBtn?.querySelector?.(".btn__text");
        label && (label.textContent = translate("ui.buttons.login_success", "Acesso liberado ✔"));
        setTimeout(() => {
          setSubmitLoading(false);
          hideLogin();
          window.dispatchEvent(new CustomEvent("auth:login"));
          typeof window.mostrarMensagem == "function" && window.mostrarMensagem(translate("messages.success.login_complete", "Login realizado."), "sucesso");
        }, 250);
      } catch (err) {
        setSubmitLoading(false);
        const errorMessage = err?.message || translate("messages.errors.login_fail_generic", "Falha ao autenticar.");
        showError(errorMessage);
        typeof window.mostrarMensagem == "function" && window.mostrarMensagem(errorMessage, "erro");
      }
    });
  }

  // --- Fundo animado do login (estilo antigravity.google) ---
  // Escrito do zero em Canvas 2D, sem bibliotecas. Uma malha espaçada de
  // pontos cobre a tela, quase invisível (pontinhos cinza). Em volta do
  // mouse existe um anel grande e irregular (centro vazio): nele os pontos
  // viram traços coloridos apontando para fora, com ondas que fazem o anel
  // "respirar". O anel segue o mouse com bastante atraso (vem arrastado
  // atrás do cursor); sem mouse, ele passeia devagar sozinho pela tela. As partículas se
  // movem como se estivessem na água: uma correnteza suave leva os pontos
  // vizinhos juntos, o disco arrasta a "água" quando o mouse anda (esteira)
  // e os traços balançam como se estivessem boiando.
  const LOGIN_FX = {
    spacing: 74,            // distância média entre os pontos da malha (px)
    ringRadius: 0.16,       // raio do anel, em fração da diagonal da tela
    ringWidth: 0.085,       // meia-espessura do anel (fração da diagonal) — o centro fica vazio
    ringWobble: 0.14,       // quanto o anel é "irregular"/orgânico (0 = círculo perfeito)
    follow: 0.032,          // quão rápido o anel acompanha o mouse (0–1, menor = mais atraso)
    idleAfterMs: 4000,      // sem mexer o mouse por esse tempo → disco passeia sozinho
    dashLen: 7.5,             // comprimento máximo dos traços (px)
    dashWidth: 3.6,         // espessura dos traços (px)
    waveSpeed: 2.2,         // velocidade das ondas que saem do centro
    waveLength: 140,        // distância entre uma onda e outra (px)
    current: 0.45,          // força da correnteza (px por quadro)
    wake: 0.012,            // quanto o disco arrasta as partículas quando o mouse anda
    drag: 0.035,            // "atrito" da água (desacelera o que foi arrastado)
    sway: 0.35,             // quanto os traços balançam (radianos)
    smoothing: 0.10,        // suavização dos traços (menor = mais fluido/lento para reagir)
    maxWake: 14,            // limite da velocidade do disco usada na esteira (evita "tranco")
    cardFade: 0.15,         // opacidade relativa atrás do formulário e do rodapé
    dot: "120,135,128",
    dotAlpha: 0.28,
    // gradiente em volta do anel: verde Irricontrol → limão → verde-água → azul-petróleo → verde escuro
    colors: [[31, 157, 85], [140, 198, 63], [20, 150, 130], [14, 116, 144], [14, 92, 58]]
  };
  const COLOR_BINS = 36;
  const GROW_STEPS = 6; // degraus de "crescimento" (opacidade + espessura) de cada traço

  let canvasWidth = 0;
  let canvasHeight = 0;
  let pixelRatio = 1;
  let particles = [];
  let particlesRAF = null;
  let lastFrame = 0;
  let lastPointerMove = -Infinity;
  const pointer = { x: 0, y: 0, active: false };
  const disc = { x: 0, y: 0, vx: 0, vy: 0, ready: false };
  // "Reduzir movimento" (ex.: Windows com efeitos de animação desligados):
  // o efeito continua funcionando, só que mais calmo.
  const calmMotion = window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches;
  const motionScale = calmMotion ? 0.5 : 1;
  const loginCard = qs("#login-overlay .card");
  const loginFooter = qs("#login-overlay .login-footer");
  const loginBrand = qs("#login-overlay .brand");

  // Cores pré-calculadas para cada faixa de ângulo (gradiente circular)
  const binColors = Array.from({ length: COLOR_BINS }, (_, i) => {
    const colors = LOGIN_FX.colors;
    const pos = (i / COLOR_BINS) * colors.length;
    const a = colors[Math.floor(pos) % colors.length];
    const b = colors[(Math.floor(pos) + 1) % colors.length];
    const f = pos - Math.floor(pos);
    return `rgb(${Math.round(a[0] + (b[0] - a[0]) * f)},${Math.round(a[1] + (b[1] - a[1]) * f)},${Math.round(a[2] + (b[2] - a[2]) * f)})`;
  });

  function resizeCanvas() {
    if (!particlesCanvas || !particlesCtx) return;
    pixelRatio = Math.min(window.devicePixelRatio || 1, 2);
    canvasWidth = window.innerWidth;
    canvasHeight = window.innerHeight;
    particlesCanvas.width = Math.floor(canvasWidth * pixelRatio);
    particlesCanvas.height = Math.floor(canvasHeight * pixelRatio);
    particlesCanvas.style.width = "100%";
    particlesCanvas.style.height = "100%";
    particlesCtx.setTransform(pixelRatio, 0, 0, pixelRatio, 0, 0);
  }

  function initParticles() {
    const s = window.innerWidth <= 768 ? LOGIN_FX.spacing * 0.8 : LOGIN_FX.spacing;
    const jitter = s * 0.45;
    particles = [];
    for (let y = s / 2; y < canvasHeight + s; y += s) {
      for (let x = s / 2; x < canvasWidth + s; x += s) {
        particles.push({
          x: x + (Math.random() * 2 - 1) * jitter,
          y: y + (Math.random() * 2 - 1) * jitter,
          vx: 0,
          vy: 0,
          phase: Math.random() * Math.PI * 2,
          wob: 1.5 + Math.random() * 2.5,      // quanto cada ponto "flutua" no lugar
          size: 0.65 + Math.random() * 0.35,   // variação de tamanho
          grow: 0.025 + Math.random() * 0.045  // ritmo próprio de aparecer/sumir (mais orgânico)
        });
      }
    }
    if (!disc.ready) {
      disc.x = canvasWidth * 0.5;
      disc.y = canvasHeight * 0.5;
      disc.ready = true;
    }
  }

  const smooth = (e0, e1, x) => {
    const k = Math.min(1, Math.max(0, (x - e0) / (e1 - e0)));
    return k * k * (3 - 2 * k);
  };

  function drawParticles(now, dt) {
    const ctx = particlesCtx;
    const t = (now / 1000) * motionScale;
    const w = canvasWidth;
    const h = canvasHeight;

    // Para onde o disco vai: mouse, ou um passeio lento se o mouse está parado
    let tx = pointer.x;
    let ty = pointer.y;
    if (!pointer.active || now - lastPointerMove > LOGIN_FX.idleAfterMs) {
      tx = w * (0.5 + 0.22 * Math.cos(t * 0.17));
      ty = h * (0.5 + 0.18 * Math.sin(t * 0.23));
    }
    const k = 1 - Math.pow(1 - LOGIN_FX.follow, dt);
    const ndx = (tx - disc.x) * k;
    const ndy = (ty - disc.y) * k;
    disc.x += ndx;
    disc.y += ndy;
    // velocidade do disco também suavizada e limitada (mouse rápido não dá tranco)
    let dvx = ndx / dt;
    let dvy = ndy / dt;
    const dsp = Math.hypot(dvx, dvy);
    if (dsp > LOGIN_FX.maxWake) {
      dvx *= LOGIN_FX.maxWake / dsp;
      dvy *= LOGIN_FX.maxWake / dsp;
    }
    const vk = 1 - Math.pow(0.85, dt);
    disc.vx += (dvx - disc.vx) * vk;
    disc.vy += (dvy - disc.vy) * vk;

    const smoothK = 1 - Math.pow(1 - LOGIN_FX.smoothing, dt);
    const diag = Math.hypot(w, h);
    const ringR = diag * LOGIN_FX.ringRadius * (1 + 0.04 * Math.sin(t * 1.3)); // anel "respira"
    const ringW = diag * LOGIN_FX.ringWidth;
    const R = ringR + ringW; // raio externo (usado na esteira)
    const rotate = t * 0.15; // o gradiente de cores gira devagar

    // Áreas onde as partículas ficam fracas (logo, formulário e rodapé)
    const fadeRects = [loginBrand, loginCard, loginFooter]
      .map((el) => el?.getBoundingClientRect())
      .filter((r) => r && r.width > 0);

    const dots = new Path2D();
    const NP = COLOR_BINS * GROW_STEPS;
    const dashes = Array.from({ length: NP }, () => new Path2D());
    const faded = Array.from({ length: NP }, () => new Path2D());
    const used = new Uint8Array(NP);
    const usedFaded = new Uint8Array(NP);

    for (const p of particles) {
      // --- Água ---
      // Correnteza: redemoinhos suaves que mudam com o tempo. Vem de uma
      // "função de corrente" (fluxo sem ralos), então os pontos vizinhos
      // andam juntos e não se acumulam num lugar só com o passar do tempo.
      const A = 0.0035 * p.x + 0.40 * t;
      const B = 0.0042 * p.y - 0.30 * t;
      const C = 0.0022 * p.x - 0.0031 * p.y + 0.25 * t;
      const cx = (-0.0042 * Math.sin(A) * Math.sin(B) - 0.6 * 0.0031 * Math.cos(C)) / 0.0042;
      const cy = (-0.0035 * Math.cos(A) * Math.cos(B) - 0.6 * 0.0022 * Math.cos(C)) / 0.0042;
      // Esteira: perto do disco, a "água" é arrastada junto com o mouse
      const ddx = p.x - disc.x;
      const ddy = p.y - disc.y;
      const near = Math.max(0, 1 - Math.hypot(ddx, ddy) / (R * 0.9));
      p.vx += disc.vx * LOGIN_FX.wake * near * near * dt;
      p.vy += disc.vy * LOGIN_FX.wake * near * near * dt;
      // Atrito da água: o arrasto vai perdendo força devagar
      const fr = Math.pow(1 - LOGIN_FX.drag, dt);
      p.vx *= fr;
      p.vy *= fr;
      p.x += (cx * LOGIN_FX.current * motionScale + p.vx) * dt;
      p.y += (cy * LOGIN_FX.current * motionScale + p.vy) * dt;
      // Sai de um lado, entra do outro
      if (p.x < -40) p.x += w + 80; else if (p.x > w + 40) p.x -= w + 80;
      if (p.y < -40) p.y += h + 80; else if (p.y > h + 40) p.y -= h + 80;
      // Boiando: sobe e desce de leve
      const x0 = p.x + Math.cos(t * 1.1 + p.phase) * p.wob;
      const y0 = p.y + Math.sin(t * 0.9 + p.phase * 1.3) * p.wob;

      const dx = x0 - disc.x;
      const dy = y0 - disc.y;
      const d = Math.hypot(dx, dy) || 0.001;

      // visibilidade: só numa faixa em forma de anel (centro vazio). O raio
      // do anel varia com o ângulo e com o tempo → formato orgânico, que
      // vai se deformando devagar, como no exemplo.
      const a = Math.atan2(dy, dx);
      const wob = LOGIN_FX.ringWobble;
      const rc = ringR * (1 + wob * 0.65 * Math.sin(3 * a + t * 0.7) + wob * 0.35 * Math.sin(5 * a - t * 1.1 + 1.3));
      const v = smooth(rc - ringW, rc - ringW * 0.3, d) * (1 - smooth(rc + ringW * 0.3, rc + ringW, d));

      // ondas saindo do centro: empurram o ponto e mudam o tamanho do traço
      const wave = 0.5 + 0.5 * Math.sin(d / LOGIN_FX.waveLength * Math.PI * 2 - t * LOGIN_FX.waveSpeed * 2);
      const ux = dx / d;
      const uy = dy / d;
      const push = wave * 7 * v;
      const targetLen = v < 0.06 ? 0 : LOGIN_FX.dashLen * p.size * v * (0.55 + 0.45 * wave);

      // --- Suavização (sem tremida) ---
      // Em vez de pular direto pro valor novo a cada quadro, cada partícula
      // "persegue" o valor novo aos poucos: direção, tamanho e empurrão.
      // Com o mouse rápido, o centro do disco salta e esses valores mudam
      // de repente — suavizando, o traço gira e cresce de forma fluida.
      if (p.rx === undefined) {
        p.rx = ux; p.ry = uy; p.len = targetLen; p.push = push;
      } else {
        p.rx += (ux - p.rx) * smoothK;
        p.ry += (uy - p.ry) * smoothK;
        // tamanho muda no ritmo da própria partícula: cada uma aparece
        // e some num tempo um pouco diferente (nada "nasce de uma vez")
        p.len += (targetLen - p.len) * (1 - Math.pow(1 - p.grow, dt));
        p.push += (push - p.push) * smoothK;
      }
      const rl = Math.hypot(p.rx, p.ry) || 1;
      const rx = p.rx / rl;
      const ry = p.ry / rl;
      const x = x0 + rx * p.push;
      const y = y0 + ry * p.push;
      const len = p.len;
      // quanto o traço já "cresceu" (0 = só o pontinho cinza, 1 = traço cheio)
      const g = Math.min(1, len / (LOGIN_FX.dashLen * 0.55));
      if (g < 0.35) dots.rect(x - 0.7, y - 0.7, 1.4, 1.4); // pontinho some aos poucos enquanto o traço aparece
      const step = Math.min(GROW_STEPS - 1, Math.floor(g * GROW_STEPS));
      if (g < 0.08) continue;

      // Traço balança como se estivesse boiando
      const sw = Math.sin(t * 1.6 + p.phase) * LOGIN_FX.sway;
      const cs = Math.cos(sw);
      const sn = Math.sin(sw);
      const ox = rx * cs - ry * sn;
      const oy = rx * sn + ry * cs;

      // cor pelo ângulo (usa a direção suavizada, então a cor também não pisca)
      let ang = Math.atan2(ry, rx) - rotate;
      ang = ((ang % (Math.PI * 2)) + Math.PI * 2) % (Math.PI * 2);
      const bin = Math.floor((ang / (Math.PI * 2)) * COLOR_BINS) % COLOR_BINS;

      let inFade = false;
      for (const r of fadeRects) {
        if (x > r.left - 24 && x < r.right + 24 && y > r.top - 24 && y < r.bottom + 24) { inFade = true; break; }
      }
      const idx = bin * GROW_STEPS + step;
      const path = inFade ? faded[idx] : dashes[idx];
      const half = Math.max(0.4, len * 0.5);
      path.moveTo(x - ox * half, y - oy * half);
      path.lineTo(x + ox * half, y + oy * half);
      (inFade ? usedFaded : used)[idx] = 1;
    }

    ctx.clearRect(0, 0, w, h);
    ctx.fillStyle = `rgba(${LOGIN_FX.dot},${LOGIN_FX.dotAlpha})`;
    ctx.fill(dots);
    ctx.lineCap = "round";
    for (let s = 0; s < GROW_STEPS; s++) {
      // traço novo começa fino e transparente e vai engrossando/ganhando cor
      const k = (s + 1) / GROW_STEPS;
      ctx.lineWidth = 1.4 + (LOGIN_FX.dashWidth - 1.4) * k;
      for (let i = 0; i < COLOR_BINS; i++) {
        const idx = i * GROW_STEPS + s;
        if (!used[idx] && !usedFaded[idx]) continue;
        ctx.strokeStyle = binColors[i];
        if (used[idx]) {
          ctx.globalAlpha = 0.9 * k;
          ctx.stroke(dashes[idx]);
        }
        if (usedFaded[idx]) {
          ctx.globalAlpha = 0.9 * k * LOGIN_FX.cardFade;
          ctx.stroke(faded[idx]);
        }
      }
    }
    ctx.globalAlpha = 1;
  }

  function animateParticles(now) {
    if (!particlesCtx) return;
    // dt em "quadros de 60 fps" (1 = 16,7 ms) — mesma velocidade em 60/120/144 Hz
    const dt = lastFrame ? Math.min(3, (now - lastFrame) / 16.667) : 1;
    lastFrame = now;
    if (!document.hidden) drawParticles(now, dt);
    particlesRAF = requestAnimationFrame(animateParticles);
  }

  function startParticles() {
    if (!particlesCtx || particlesRAF !== null) return;
    lastFrame = 0;
    particlesRAF = requestAnimationFrame(animateParticles);
  }

  function stopParticles() {
    if (particlesRAF === null) return;
    cancelAnimationFrame(particlesRAF);
    particlesRAF = null;
  }

  function setupParticles() {
    if (!particlesCanvas || !particlesCtx) return;
    resizeCanvas();
    initParticles();
    let resizeTimer = null;
    window.addEventListener("resize", () => {
      clearTimeout(resizeTimer);
      resizeTimer = setTimeout(() => {
        resizeCanvas();
        initParticles();
      }, 120);
    });
    window.addEventListener("pointermove", (event) => {
      pointer.x = event.clientX;
      pointer.y = event.clientY;
      pointer.active = true;
      lastPointerMove = performance.now();
    }, { passive: true });
    document.addEventListener("mouseleave", () => {
      pointer.active = false;
    });
    window.addEventListener("pointerup", (event) => {
      if (event.pointerType !== "mouse") pointer.active = false; // dedo saiu da tela
    });
  }

  function loadLoginVersion() {
    const el = qs("#login-version");
    if (!el) return;
    fetch(`${window.BACKEND_URL}${window.API_PREFIX}/version`)
      .then((res) => (res.ok ? res.json() : null))
      .then((data) => {
        if (data?.version) el.textContent = `v${data.version}`;
      })
      .catch(() => {});
  }

  // Seletor de idioma do login (menu suspenso no canto superior direito).
  // A troca em si é feita pelo i18n.js (cliques em [data-lang]); aqui só
  // abre/fecha o menu e mantém o nome do botão igual ao idioma atual,
  // seguindo o atributo `lang` do <html>.
  function setupLoginLangDropdown() {
    const wrap = qs("#login-lang");
    const toggle = qs("#login-lang-toggle");
    const menu = qs("#login-lang-menu");
    const nameEl = qs("#login-lang-name");
    if (!wrap || !toggle || !menu || toggle.dataset.bound) return;
    toggle.dataset.bound = "1";

    const options = Array.from(menu.querySelectorAll("[data-lang]"));

    const setOpen = (open) => {
      menu.hidden = !open;
      toggle.setAttribute("aria-expanded", String(open));
      wrap.classList.toggle("is-open", open);
      if (open) (options.find((o) => o.classList.contains("is-active")) || options[0])?.focus();
    };

    toggle.addEventListener("click", (event) => {
      event.stopPropagation();
      setOpen(menu.hidden);
    });

    options.forEach((btn) => btn.addEventListener("click", () => {
      setOpen(false);
      toggle.focus();
    }));

    menu.addEventListener("keydown", (event) => {
      if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
      event.preventDefault();
      const i = options.indexOf(document.activeElement);
      const next = event.key === "ArrowDown" ? (i + 1) % options.length : (i - 1 + options.length) % options.length;
      options[next].focus();
    });

    document.addEventListener("click", (event) => {
      !menu.hidden && !wrap.contains(event.target) && setOpen(false);
    });
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && !menu.hidden) {
        setOpen(false);
        toggle.focus();
      }
    });

    const syncCurrent = () => {
      const lang = document.documentElement.lang;
      const current = options.find((o) => o.dataset.lang === lang);
      if (!current) return;
      nameEl && (nameEl.textContent = current.querySelector("span").textContent);
      const flagEl = qs("#login-lang-flag");
      flagEl && (flagEl.src = current.querySelector("img").src);
      options.forEach((o) => {
        const on = o === current;
        o.classList.toggle("is-active", on);
        o.setAttribute("aria-checked", String(on));
      });
    };
    new MutationObserver(syncCurrent).observe(document.documentElement, { attributes: true, attributeFilter: ["lang"] });
    syncCurrent();
  }

  // "Esqueceu sua senha?": só aparece se houver uma página de recuperação
  // configurada em assets/js/config.js (window.PASSWORD_RECOVERY_URL).
  function setupForgotPassword() {
    const wrap = qs("#login-forgot");
    const link = qs("#login-forgot-link");
    const url = (window.PASSWORD_RECOVERY_URL || "").trim();
    if (!wrap || !link || !url) return;
    link.href = url;
    if (/^https?:\/\//i.test(url)) {
      link.target = "_blank";
      link.rel = "noopener noreferrer";
    }
    wrap.hidden = false;
  }

  // Termos e Privacidade: viram link se a URL estiver em assets/js/config.js
  function setupLegalLinks() {
    [["#login-terms-link", window.TERMS_URL], ["#login-privacy-link", window.PRIVACY_URL]].forEach(([sel, raw]) => {
      const link = qs(sel);
      const url = (raw || "").trim();
      if (!link || !url) return;
      link.href = url;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      link.classList.add("login-legal-link");
    });
  }

  function init() {
    setupLegalLinks();
    setupForgotPassword();
    setupPasswordToggle();
    setupLoginForm();
    setupLoginLangDropdown();
    setupParticles();
    loadLoginVersion();
    logoutBtn?.addEventListener("click", async () => {
      // Pede confirmação se tiver estudo na tela (ele não fica salvo)
      if (typeof window.hasStudyContent == "function" && window.hasStudyContent() && typeof window.showCustomConfirm == "function") {
        const ok = await window.showCustomConfirm(translate("messages.confirm.logout_study", "Você tem um estudo aberto que não fica salvo. Exporte o KMZ antes de sair. Sair mesmo assim?"));
        if (!ok) return;
      }
      logout();
    });

    const existingToken = getToken();
    existingToken && scheduleSessionExpiry(existingToken) ? hideLogin() : showLogin();
  }

  window.Auth = {
    showLogin,
    hideLogin,
    getToken,
    setToken,
    logout
  };

  document.addEventListener("DOMContentLoaded", init);
})();
