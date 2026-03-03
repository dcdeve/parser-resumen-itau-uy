# parser-resumen-itau

[![CI](https://github.com/dcdeve/parser-resumen-itau/actions/workflows/ci.yml/badge.svg)](https://github.com/dcdeve/parser-resumen-itau/actions/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

Extrae transacciones de estados de cuenta VISA de Itaú Uruguay (PDF) y las exporta a CSV.

## Características

- Parsea los tres campos de importe: origen (ej. ARS), pesos uruguayos (UYU) y dólares (USD)
- Detecta cuotas (`4/ 6` → `installment_current=4`, `installment_total=6`)
- Clasifica cada transacción por tipo: `purchase`, `payment`, `iva_reduction`, `interest_compensatory`, `interest_late`, `insurance`, `reversal`, `charge`
- Filtra por tarjeta con `--card`
- Valida que la suma extraída coincida con el saldo reportado en el PDF (UYU y USD)
- Calibración dinámica de columnas por página — funciona aunque el layout cambie levemente

## Requisitos

- Python 3.10+
- [pdfplumber](https://github.com/jsvine/pdfplumber)

## Instalación

```bash
python -m venv .venv
source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

## Uso

```bash
# Parsear un estado de cuenta (salida: mismo nombre con extensión .csv)
python parser.py V_202601.pdf

# Filtrar por tarjeta específica
python parser.py V_202601.pdf --card 2010

# Especificar archivo de salida
python parser.py V_202601.pdf --card 2010 --out gastos_enero.csv

# Cambiar el delimitador (por ejemplo tabulación, útil para pegar directo en Excel)
python parser.py V_202601.pdf --card 2010 --out gastos_enero.csv --delimiter $'\t'
```

### Opciones

| Argumento | Descripción |
|-----------|-------------|
| `pdf` | Ruta al PDF del estado de cuenta |
| `--card LAST4` | Filtra por los últimos 4 dígitos de la tarjeta. Pagos e intereses siempre se incluyen. |
| `--out FILE` | Ruta de salida del CSV (por defecto: mismo nombre que el PDF) |
| `--delimiter CHAR` | Delimitador de columnas en el CSV (por defecto: `;`) |

## Formato del CSV

Cada fila representa una transacción:

| Campo | Descripción |
|-------|-------------|
| `date` | Fecha en formato `YYYY-MM-DD` |
| `card_last4` | Últimos 4 dígitos de la tarjeta (vacío para pagos e intereses) |
| `description` | Descripción del comercio o concepto |
| `installment_current` | Número de cuota actual (vacío si no aplica) |
| `installment_total` | Total de cuotas (vacío si no aplica) |
| `amount_origin` | Importe en moneda de origen (ej. ARS para compras en Argentina) — usa coma decimal |
| `origin_currency` | Moneda de origen (`ARS`, `USD`, etc.) |
| `amount_uyu` | Importe en pesos uruguayos — usa coma decimal |
| `amount_usd` | Importe en dólares — usa coma decimal |
| `tx_type` | Tipo de transacción (ver tabla abajo) |

### Tipos de transacción (`tx_type`)

| Valor | Descripción |
|-------|-------------|
| `purchase` | Compra en comercio |
| `payment` | Pago del resumen |
| `iva_reduction` | Reducción de IVA (Ley 17934) |
| `interest_compensatory` | Interés compensatorio |
| `interest_late` | Interés punitorio |
| `insurance` | Seguro de vida |
| `reversal` | Reversión / contracargo |
| `charge` | Cargo bancario genérico |

## Validación

El script valida automáticamente que la suma de todas las transacciones (excluyendo pagos) coincida con el saldo reportado en el encabezado del PDF, tanto en UYU como en USD. Si hay discrepancia, lo reporta en la consola.

```
--- Validation Summary ---
  Transactions extracted :  127
  By type                : {'payment': 1, 'purchase': 105, 'iva_reduction': 16, ...}
  Balance UYU  extracted :    73,202.04  reported: 73202.04
  Balance USD  extracted :     3,122.26  reported: 3122.26
  Errors found           : 0
  Status       : PASSED
```

## Notas técnicas

El PDF de Itaú Uruguay no tiene una capa de texto estructurada en la cabecera de columnas — es un elemento gráfico. La extracción se basa enteramente en las coordenadas `x`/`y` de cada palabra según `pdfplumber`.

- **Fechas** (DD MM YY): banda horizontal `x` ≈ 60–106
- **Tarjeta**: banda `x` ≈ 106–140
- **Descripción**: banda `x` ≈ 140–375; sub-dividida en zona de descripción (≤ mitad) y zona de cuotas (> mitad)
- **Importes**: clasificados por el borde derecho (`x1`) — Origen ≤ 420, UYU ≤ 480, USD > 480

Las filas sin fecha (intereses, seguros) se detectan por posición vertical y filtros heurísticos, no por contenido de texto, para mayor resiliencia ante nuevos conceptos bancarios.
