// ÚNICA fonte da URL do backend: config.js é carregado no <head>, antes de
// todos os outros scripts (auth.js, bundles), que só leem window.BACKEND_URL.
(function() {
  const isLocal = location.hostname === "localhost" || location.hostname === "127.0.0.1";
  window.BACKEND_URL = isLocal ? "http://localhost:8000" : "https://irricontrol-connect.onrender.com";
  window.API_PREFIX = "/api/v1";
})();
