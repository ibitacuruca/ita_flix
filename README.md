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

## Culto ao vivo nas TVs

As TVs podem mostrar o culto ao vivo com pouco atraso (menos de 1 s por WebRTC, ou 1 a 3 s
por LL-HLS, conforme a rede), pela rede da igreja, sem passar pela internet. O OBS manda uma **segunda saída**
(além do YouTube) para o servidor de vídeo [MediaMTX](https://github.com/bluenviron/mediamtx),
que só repassa o vídeo, sem converter. O ItaFlix pergunta ao MediaMTX se há sinal e o player da TV:

1. tenta **WebRTC** (menor atraso);
2. se não der, usa **LL-HLS**;
3. sem sinal local (ou se os dois falharem), mostra a **reserva**: a live do YouTube.

No painel:

- **Configurações da TV → Culto ao vivo nesta TV**: *Automático* (padrão; a playlist pausa enquanto
  houver sinal e volta quando o OBS parar), *Sempre* (só o culto; sem sinal, mostra a reserva ou
  "Aguardando") ou *Desligado*.
- **Culto ao vivo**: mostra se o sinal está chegando, o link da reserva do YouTube (link da live
  ou do canal, `https://www.youtube.com/channel/UC...`) e a opção **Menor atraso (WebRTC)**.

### Servidor

Os arquivos ficam em `servidor/`: `mediamtx.yml` (portas e permissões), `mediamtx.service` e
`instalar-ao-vivo.sh`. Portas: RTMP 1935 e SRT 8890/udp (entrada do OBS, aceita só da rede
192.168.10.x), LL-HLS 8091, WebRTC 8092 e 8189/udp, API local 9997.
O ItaFlix lê `ITAFLIX_LIVE_API`, `ITAFLIX_LIVE_HLS_PORT` e `ITAFLIX_LIVE_WEBRTC_PORT` se as
portas forem outras. O MediaMTX gera sozinho uma cópia `ao-vivo-tv` com o áudio em Opus
(o WebRTC não toca AAC). Só o áudio é convertido, com prioridade baixa.

### Configurar o OBS (segunda saída, sem mexer na live do YouTube)

1. Instale o plugin **Multiple RTMP outputs** (obs-multi-rtmp), na versão compatível com o seu OBS.
2. No painel **Multiple output** do OBS, clique em **Add new target**:
   - Nome: `TVs da igreja`
   - Servidor: `rtmp://192.168.10.207/` e chave: `ao-vivo`
   - Codificação: **usar o mesmo codificador da transmissão principal** (não gasta mais CPU).
3. Para o menor atraso, em **Configurações → Saída → Transmissão** do OBS:
   **Intervalo de quadro-chave = 1 s** e **B-frames = 0** (o YouTube aceita normalmente).
   Com B-frames, o WebRTC pode travar: desmarque **Menor atraso (WebRTC)** no painel.
4. Clique em **Start** no alvo "TVs da igreja" junto com a live. O painel do ItaFlix mostra
   **● recebendo o culto** e as TVs no modo Automático trocam para o culto.

Para testar sem o OBS: abra `http://192.168.10.207:8091/ao-vivo/` no navegador.

## TV na vertical

Em **Configurações da TV → Orientação**, escolha *Vertical (girar 90° à direita)* ou *(à esquerda)*,
conforme o lado para onde a TV foi virada. O player inteiro gira: playlist e culto ao vivo.

## Tela de computador (telão, projetor)

Em **🖥 Tela de computador** (no topo do painel) cadastre um computador ligado a um telão. Ele
tem a sua playlist e o seu modo de culto ao vivo, como uma TV, mas não usa Chromecast: abra no
navegador dele (Chrome ou Edge) o link que o painel mostra e clique uma vez na tela, para ficar em
tela cheia e com som. A agenda e o ligar/desligar não valem para ela.

- **Na rede da igreja:** use o link `http://192.168.10.207:8090/...`.
- **Fora da igreja (ex.: evento na praça):** o computador precisa estar na VPN WireGuard e usar o
  link `http://10.8.0.15:8090/...`. O vídeo vem da igreja pela internet: a internet da igreja
  precisa de upload sobrando (cerca da taxa do OBS, ex.: 4 a 6 Mbps) e o atraso cresce um pouco.
  Se o OBS estiver no próprio evento, é melhor ligar o telão direto na saída do OBS.

## Como funciona

- **Player** (`/player?tv=<id>`): página que roda a playlist daquela TV em loop. O servidor a
  transmite para cada TV pelo receptor DashCast do Chromecast.
- **Ligar/desligar**: Google TV / Android TV pelo protocolo de controle remoto (portas 6466/6467);
  LG webOS pela API de rede do webOS (portas 3000/3001) para desligar e Wake-on-LAN para ligar.
- **LG acordada**: a LG liga o protetor de tela (relógio na tela) poucos minutos depois de
  começar a transmissão. Durante a transmissão ou no horário da agenda, o ItaFlix confere a
  cada 30 s e, se ela estiver no protetor, aperta volume + e volume − pela rede para acordá-la.
  O aviso de volume aparece rapidamente na tela, mas o volume continua o mesmo.
- **Ao vivo**: ver a seção *Culto ao vivo nas TVs*.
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
