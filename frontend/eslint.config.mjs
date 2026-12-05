// ESLint mínimo do frontend. Rodar: npm run lint
//
// Os arquivos de assets/js são scripts clássicos que compartilham um único
// escopo global (concatenados por scripts/build-js.mjs): funções de um
// arquivo são usadas em outro sem import. Por isso no-undef fica desligado;
// o foco são erros reais (código inalcançável, chaves duplicadas, etc.).
import js from "@eslint/js";
import globals from "globals";

export default [
  { ignores: ["dist/**", "node_modules/**"] },
  js.configs.recommended,
  {
    files: ["assets/js/**/*.js"],
    languageOptions: {
      ecmaVersion: 2023,
      sourceType: "script",
      globals: { ...globals.browser, L: "readonly", lucide: "readonly" },
    },
    rules: {
      "no-undef": "off",
      // Funções globais definidas aqui e chamadas em outro arquivo parecem "sem uso".
      "no-unused-vars": "off",
      "no-empty": ["error", { allowEmptyCatch: true }],
    },
  },
  {
    files: ["service-worker.js"],
    languageOptions: { sourceType: "script", globals: { ...globals.serviceworker } },
  },
  {
    files: ["scripts/**/*.mjs", "eslint.config.mjs"],
    languageOptions: { sourceType: "module", globals: { ...globals.node } },
  },
];
