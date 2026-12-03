# ItaFlix

Sinalização digital local para TVs com Chromecast embutido (Google TV / Android TV;
testado em TV TCL). Controla várias TVs, cada uma com a sua playlist de vídeos, imagens,
páginas web e YouTube e a sua agenda; transmite pelo Chromecast e liga/desliga as TVs
Google TV / Android TV e LG webOS em horários programados.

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

1. A seção **TVs na rede** (no fim do painel) busca as TVs sozinha; clique em **Adicionar** em
   cada TV que o ItaFlix vai controlar (ou digite o IP). Cada TV vira uma aba no topo do painel.
   Se houver uma só TV na rede, ela é cadastrada sozinha.
2. Escolha a aba da TV. Em **Configurações da TV**, dê um nome (ex.: Recepção) e pareie uma vez,
   para o ItaFlix poder ligar e desligar a TV pela rede:
   - **Google TV / Android TV:** clique em **Iniciar pareamento** e digite o código que aparece na TV.
   - **LG webOS:** ative **Ligar via Wi‑Fi** nas configurações da LG, clique em **Parear** e
     escolha **Aceitar** no aviso que aparece na TV. A LG é ligada por Wake-on-LAN.
   - Em TVs LG, desative também **Desligar automaticamente após 4 horas** e o
     **Desligamento automático** da economia de energia, senão ela entra em espera sozinha.
3. Em **Playlist**, envie vídeos (mp4/webm) e imagens, ou adicione links de páginas e do YouTube.
   Para começar igual a outra TV, use **Copiar a playlist de outra TV**.
4. Clique em **▶ Transmitir na TV** para testar.
5. Em **Agenda**, escolha dias e horários, marque **Agenda ativa** e salve. Cada TV tem a sua.

O computador precisa ficar ligado, na mesma rede das TVs, nos horários da agenda.
Se o IP de uma TV mudar (por exemplo, quando o roteador reinicia), o ItaFlix a encontra de novo
pelo identificador do Chromecast.

## Como funciona

- **Player** (`/player?tv=<id>`): página que roda a playlist daquela TV em loop. O servidor a
  transmite para cada TV pelo receptor DashCast do Chromecast.
- **Ligar/desligar**: Google TV / Android TV pelo protocolo de controle remoto (portas 6466/6467);
  LG webOS pela API de rede do webOS (portas 3000/3001) para desligar e Wake-on-LAN para ligar.
- **LG acordada**: a LG liga o protetor de tela (relógio na tela) poucos minutos depois de
  começar a transmissão. Durante a transmissão ou no horário da agenda, o ItaFlix confere a
  cada 30 s e, se ela estiver no protetor, aperta volume + e volume − pela rede para acordá-la.
  O aviso de volume aparece rapidamente na tela, mas o volume continua o mesmo.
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
