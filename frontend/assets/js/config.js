(function() {
  const isLocal = location.hostname === "localhost" || location.hostname === "127.0.0.1";
  window.BACKEND_URL = isLocal ? "http://localhost:8000" : "https://irricontrol-connect.onrender.com";
  window.API_PREFIX = "/api/v1";

  // Link "Esqueceu sua senha?" da tela de login. Vazio = o link fica escondido
  // (evita link quebrado). Coloque aqui a página de recuperação de senha
  // quando ela existir, ex.: "https://.../user/password-recovery".
  window.PASSWORD_RECOVERY_URL = "";

  // Links "Termos e Condições" e "Política de Privacidade" do login.
  // Vazio = fica como texto normal. Preencha com as URLs oficiais.
  window.TERMS_URL = "";
  window.PRIVACY_URL = "";
})();
