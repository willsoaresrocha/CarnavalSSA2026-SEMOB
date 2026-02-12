// semob_data.js
// Edite apenas estes números.

const SEMOB_CONFIG = {
  eventStart: "2026-02-12",
  eventEnd:   "2026-02-17",

  exits: [
    { id: 1, label: "Saída 1" },
    { id: 2, label: "Saída 2" },
  ],
  entries: [
    { id: 3, label: "Chegada 1" },
    { id: 4, label: "Chegada 2" },
  ],
};

// >>>> Dados MANUAIS <<<<
// - today: números do “hoje (acumulado do dia)” por portal
// - daily: números por dia (um objeto por data) por portal
const SEMOB_MANUAL = {
  today: {
    "2026-02-12": { // data do “hoje” (troque quando virar o dia)
      exits:   { 1: 10, 2: 20 },
      entries: { 3: 35, 4: 10 },
    }
  },

  daily: {
    "2026-02-12": { exits: { 1: 10, 2: 20 }, entries: { 3: 35, 4: 10 } },
    "2026-02-13": { exits: { 1:  0, 2:  0 }, entries: { 3:  0, 4:  0 } },
    "2026-02-14": { exits: { 1:  0, 2:  0 }, entries: { 3:  0, 4:  0 } },
    "2026-02-15": { exits: { 1:  0, 2:  0 }, entries: { 3:  0, 4:  0 } },
    "2026-02-16": { exits: { 1:  0, 2:  0 }, entries: { 3:  0, 4:  0 } },
    "2026-02-17": { exits: { 1:  0, 2:  0 }, entries: { 3:  0, 4:  0 } },
  }
};
