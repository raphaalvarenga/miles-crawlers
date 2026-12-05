export const EXTENSION_VERSION = chrome.runtime.getManifest().version;

export const DEFAULT_SETTINGS = {
  enabled: true,
  bridgeUrl: "http://127.0.0.1:8765",
  token: "",
  consumerName: "", // como este Chrome aparece na lista de extensões da ponte
  providers: ["smiles", "azul", "latam"],
  delayMinS: 8,     // intervalo aleatório entre buscas da mesma companhia
  delayMaxS: 20,
  // Teto de páginas abertas por hora, separado por companhia: uma rodada grande da Smiles
  // não pode gastar a cota da Azul (antes era um teto só para o Chrome todo).
  maxPerHourBy: { smiles: 60, azul: 40, latam: 40 },
  foreground: false // abrir a aba da busca em primeiro plano
};

/** Teto por hora daquela companhia (o padrão cobre companhia sem valor salvo). */
export function hourLimit(settings, provider) {
  const value = Number((settings.maxPerHourBy || {})[provider]);
  return Number.isFinite(value) && value >= 1 ? value : DEFAULT_SETTINGS.maxPerHourBy[provider] ?? 40;
}

// Por provider: de onde a URL do job pode vir, quanto esperar a resposta e quanto tempo
// fica pausado depois de uma verificação anti-bot (passado esse prazo, volta sozinho).
// Azul: o bloqueio da Akamai ("acesso foi limitado momentaneamente") não tem o que
// resolver e passa sozinho. Smiles: o "Eu sou humano" dá para resolver na aba; o prazo
// só evita que o programa fique parado para sempre se ninguém resolver.
export const PROVIDERS = {
  smiles: {
    label: "Smiles",
    allowedHosts: ["www.smiles.com.br"],
    pageTimeoutMs: 60_000,
    blockPauseMs: 60 * 60_000,
  },
  azul: {
    label: "Azul (TudoAzul)",
    allowedHosts: ["www.voeazul.com.br"],
    pageTimeoutMs: 60_000,
    blockPauseMs: 20 * 60_000,
  },
  latam: {
    label: "LATAM (LATAM Pass)",
    allowedHosts: ["www.latamairlines.com"],
    pageTimeoutMs: 60_000,
    blockPauseMs: 30 * 60_000,
  },
};

/** Até quando vai a pausa por bloqueio (pausa gravada antes da 0.8.1 não tem `until`). */
export function pauseEnds(provider, entry) {
  if (Number.isFinite(entry && entry.until)) return entry.until;
  return ((entry && entry.since) || 0) + (PROVIDERS[provider]?.blockPauseMs ?? 30 * 60_000);
}

export async function loadSettings() {
  const { settings } = await chrome.storage.local.get("settings");
  const merged = { ...DEFAULT_SETTINGS, ...(settings || {}) };
  merged.maxPerHourBy = { ...DEFAULT_SETTINGS.maxPerHourBy, ...(settings?.maxPerHourBy || {}) };
  delete merged.maxPerHour; // até 0.6.x: teto único, substituído pelo de cada companhia
  return merged;
}

/** Identificador fixo desta instalação (a ponte usa para listar quem está conectado). */
// Uma promessa só: os laços de cada companhia pedem ao mesmo tempo e não podem gerar dois.
let consumerIdPromise = null;
export function consumerId() {
  consumerIdPromise ||= (async () => {
    const { consumerId: saved } = await chrome.storage.local.get("consumerId");
    if (saved) return saved;
    const id = crypto.randomUUID();
    await chrome.storage.local.set({ consumerId: id });
    return id;
  })();
  return consumerIdPromise;
}

export async function saveSettings(settings) {
  await chrome.storage.local.set({ settings });
}

// http só na própria máquina ou num IP de rede local (10/8, 172.16/12, 192.168/16): o token vai sem
// criptografia, então nunca por um endereço público.
export function isLocalHost(hostname) {
  if (["127.0.0.1", "localhost"].includes(hostname)) return true;
  const m = hostname.match(/^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/);
  if (!m) return false;
  const [a, b, c, d] = m.slice(1).map(Number);
  if ([a, b, c, d].some((n) => n > 255)) return false;
  return a === 10 || (a === 172 && b >= 16 && b <= 31) || (a === 192 && b === 168);
}

// A ponte só em https, ou http na máquina / na rede local.
export function bridgeUrlAllowed(url) {
  try {
    const u = new URL(url);
    return u.protocol === "https:" || (u.protocol === "http:" && isLocalHost(u.hostname));
  } catch {
    return false;
  }
}

// Padrão de permissão do Chrome para o endereço da ponte (sem porta: o padrão vale para todas).
// 127.0.0.1 e localhost já vêm no manifesto; os outros entram como permissão opcional.
export function bridgeOriginPattern(url) {
  const u = new URL(url);
  return `${u.protocol}//${u.hostname}/*`;
}

// A extensão só abre URLs https do site do provider do job.
export function jobUrlAllowed(job) {
  const provider = PROVIDERS[job && job.provider];
  if (!provider) return false;
  try {
    const u = new URL(job.url);
    return u.protocol === "https:" && provider.allowedHosts.includes(u.hostname);
  } catch {
    return false;
  }
}
