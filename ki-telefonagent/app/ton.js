// Ton für kostenlose Testgespräche: Mikrofon -> PCM16 mit 24 kHz, und zurück zum Lautsprecher.
// Läuft im AudioWorklet. Mit OpenAI-Guthaben und am Telefon wird diese Datei nicht gebraucht.
const RATE = 24000;
const PAKET = 480; // 20 Millisekunden
const VORRAT = 0.08; // Sekunden, die vor dem Abspielen gesammelt werden, damit das Netz schwanken darf
const RUECKSTAND = 0.25; // Sekunden, ab denen Pausen gekürzt werden, damit er nicht immer später antwortet
const LEISE = 0.004;

// Rechnet zwischen Abtastraten um (gefenstertes Sinc). Einfaches Weglassen von Werten klänge blechern.
class Umrechner {
  constructor(von, nach) {
    this.schritt = von / nach;
    this.grenze = Math.min(1, nach / von) * 0.94;
    this.halb = Math.ceil(16 / this.grenze);
    this.werte = new Float32Array(this.halb); // Stille als Vorlauf
    this.ort = this.halb;
  }
  rechne(neu) {
    const w = new Float32Array(this.werte.length + neu.length);
    w.set(this.werte);
    w.set(neu, this.werte.length);
    const aus = [];
    while (this.ort + this.halb < w.length) {
      const mitte = Math.floor(this.ort);
      let summe = 0;
      let gewicht = 0;
      for (let i = mitte - this.halb + 1; i <= mitte + this.halb; i++) {
        const x = i - this.ort;
        const s = x === 0 ? 1 : Math.sin(Math.PI * x * this.grenze) / (Math.PI * x * this.grenze);
        const g = s * (0.5 + 0.5 * Math.cos((Math.PI * x) / this.halb));
        summe += w[i] * g;
        gewicht += g;
      }
      aus.push(summe / gewicht);
      this.ort += this.schritt;
    }
    const weg = Math.max(0, Math.floor(this.ort) - this.halb);
    this.werte = w.slice(weg);
    this.ort -= weg;
    return aus;
  }
}

class Mikrofon extends AudioWorkletProcessor {
  constructor() {
    super();
    this.umrechner = new Umrechner(sampleRate, RATE);
    this.rest = [];
  }
  process([eingang]) {
    // Auch Stille wird geschickt: Die Stimme braucht einen durchgehenden Strom.
    this.rest.push(...this.umrechner.rechne(eingang[0] ?? new Float32Array(128)));
    while (this.rest.length >= PAKET) {
      const paket = Int16Array.from(this.rest.splice(0, PAKET), (x) => Math.max(-1, Math.min(1, x)) * 32767);
      this.port.postMessage(paket.buffer, [paket.buffer]);
    }
    return true;
  }
}

class Lautsprecher extends AudioWorkletProcessor {
  constructor() {
    super();
    this.umrechner = new Umrechner(RATE, sampleRate);
    this.stuecke = [];
    this.stelle = 0;
    this.menge = 0;
    this.spielt = false;
    this.port.onmessage = ({ data }) => this.annehmen(new Int16Array(data));
  }
  annehmen(ton) {
    const werte = Float32Array.from(ton, (x) => x / 32768);
    if (this.menge > RUECKSTAND * sampleRate && werte.every((x) => Math.abs(x) < LEISE)) return;
    const stueck = this.umrechner.rechne(werte);
    if (!stueck.length) return;
    this.stuecke.push(stueck);
    this.menge += stueck.length;
  }
  process(_, [ausgang]) {
    if (!this.spielt && this.menge >= VORRAT * sampleRate) this.spielt = true;
    if (!this.spielt) return true;
    const kanal = ausgang[0];
    for (let i = 0; i < kanal.length; i++) {
      if (!this.stuecke.length) {
        this.spielt = false; // leer: erst wieder Vorrat sammeln
        break;
      }
      kanal[i] = this.stuecke[0][this.stelle++];
      this.menge--;
      if (this.stelle === this.stuecke[0].length) {
        this.stuecke.shift();
        this.stelle = 0;
      }
    }
    return true;
  }
}

registerProcessor("mikrofon", Mikrofon);
registerProcessor("lautsprecher", Lautsprecher);
