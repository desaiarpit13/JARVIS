# Whisper Quality Test Script (Standalone)

Use these prompts with `tools/test_whisper.py` to record your own voice once and
replay the exact same audio across `base` and `small` (multilingual, CPU INT8).

Suggested recording folder (delete or ignore when finished): `tools/recordings/`.

## 1. Ordinary English
Prompt:
> Good morning Jarvis. Please open Visual Studio Code and check the weather for today.

```powershell
.\.venv\Scripts\python.exe tools\test_whisper.py --model both --duration 6 --save tools\recordings\01_ordinary.wav --play
```

## 2. Questions
Prompt:
> What is the difference between a BJT and a MOSFET when used as a high speed switch?

```powershell
.\.venv\Scripts\python.exe tools\test_whisper.py --model both --duration 6 --save tools\recordings\02_question.wav --play
```

## 3. Long Conversational Sentence
Prompt:
> I was thinking about designing a portable power supply over the weekend, maybe using a buck converter with an STM32 microcontroller to monitor voltage and current, so could you remind me what inductor value I should start with?

```powershell
.\.venv\Scripts\python.exe tools\test_whisper.py --model both --duration 14 --save tools\recordings\03_long.wav --play
```

## 4. ECE Technical Terminology
Prompt:
> Configure the op-amp with a Butterworth low-pass filter, verify the Nyquist rate, measure CMRR and slew rate on the Bode plot, and test UART, SPI, and I2C on the FPGA PCB.

```powershell
.\.venv\Scripts\python.exe tools\test_whisper.py --model both --duration 12 --save tools\recordings\04_ece_terms.wav --play
```

Optional test with an ECE vocabulary prompt hint:
```powershell
.\.venv\Scripts\python.exe tools\test_whisper.py --model both --file tools\recordings\04_ece_terms.wav --prompt "ECE terms: op-amp, Butterworth, Nyquist, CMRR, slew rate, Bode plot, UART, SPI, I2C, FPGA, PCB, MOSFET, STM32"
```

## 5. Indian English Pronunciation & Hinglish
Prompts:
- Indian English:
  > Please schedule my Electronics lab viva for tomorrow morning, and remind me to revise Kirchhoff's laws, Thevenin's theorem, and laptop charger specs before college.
- Hinglish (auto-detect or `--language hi` / `--language en`):
  > Jarvis, mera kal morning ka exam hai, please set a reminder for seven thirty AM aur mujhe notes khol kar dikhao.

```powershell
.\.venv\Scripts\python.exe tools\test_whisper.py --model both --duration 10 --save tools\recordings\05_indian_english.wav --play
.\.venv\Scripts\python.exe tools\test_whisper.py --model both --duration 10 --save tools\recordings\06_hinglish.wav --play
```

## Replay / Batch Comparison (offline, no downloads)
```powershell
.\.venv\Scripts\python.exe tools\test_whisper.py --model both --batch tools\recordings --offline --runs 2 --json tools\recordings\results.json
```
