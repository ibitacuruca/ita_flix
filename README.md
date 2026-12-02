# ItaFlix

Sinalização digital local para TVs com Google TV / Android TV (testado em TV TCL).
Monta uma playlist de vídeos, imagens, páginas web e YouTube, transmite para a TV
pelo Chromecast embutido e liga/desliga a TV em horários programados.

Nada precisa ser instalado na TV.

## Usar no Windows

1. Baixe o `ItaFlix.exe` na página [Releases](../../releases) (ou na aba Actions, último build).
2. Abra o arquivo. Se o Windows SmartScreen avisar, clique em **Mais informações → Executar assim mesmo**.
3. Na primeira vez, o Firewall do Windows pergunta se libera o acesso à rede: marque **Redes privadas** e permita.
   A TV precisa acessar este computador para buscar os vídeos.
4. O painel abre no navegador (http://localhost:8090). O ItaFlix fica como ícone perto do relógio.
   Clique com o botão direito no ícone para **Abrir painel**, ativar **Iniciar com o Windows** ou **Sair**.

Os dados (playlist, mídias, pareamento e log) ficam em `%LOCALAPPDATA%\ItaFlix`.

## Primeiros passos no painel

1. Em **TV**, o ItaFlix já procura a TV na rede sozinho. Se houver mais de uma, clique em
   **Buscar TVs na rede** e escolha **Usar esta**. Depois clique em **Iniciar pareamento**. Digite o código que aparece na tela da TV.
   Isso permite ligar e desligar a TV pela rede.
2. Em **Playlist**, envie vídeos (mp4/webm) e imagens, ou adicione links de páginas e do YouTube.
3. Clique em **▶ Transmitir na TV** para testar.
4. Em **Agenda**, escolha dias e horários, marque **Agenda ativa** e salve.

O computador precisa ficar ligado, na mesma rede da TV, nos horários da agenda.

## Como funciona

- **Player** (`/player`): página que roda a playlist em loop. O servidor a transmite para a TV
  pelo receptor DashCast do Chromecast.
- **Ligar/desligar**: protocolo de controle remoto do Android TV (portas 6466/6467).
- **Agenda**: age nas viradas de horário (ligar → transmitir; desligar → parar e desligar).
  Comandos manuais entre uma virada e outra são respeitados.
- **Páginas web**: aparecem dentro do player. Se um site não aparecer (muitos bloqueiam isso),
  marque **abrir direto**: a TV abre o site sozinho pelo tempo definido e depois volta ao player.

## Desenvolvimento

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python main.py            # com ícone na bandeja
.venv/bin/python main.py --sem-bandeja
```

O `.exe` é gerado pelo GitHub Actions (`.github/workflows/build-windows.yml`) a cada push na `main`.
Para publicar uma versão: `git tag v1.0.0 && git push --tags`.
