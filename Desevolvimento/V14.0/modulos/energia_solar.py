#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
RRFS Cameras - Monitor de Energia (câmeras solares / a bateria)

Câmeras iCSee/XMeye solares desligam quase tudo quando ninguém passa na
frente: só o Wi-Fi fica ligado em modo economia. Nesse estado:
  • o ping responde, mas com LATÊNCIA ALTA (o rádio só acorda a cada
    beacon do roteador) e com perdas ocasionais;
  • não existe vídeo — o stream cai.
Quando alguém passa (sensor PIR), a câmera acorda: o Wi-Fi sai do modo
economia e a latência CAI de forma brusca.

Este módulo mede o ping continuamente e classifica a câmera em:

    'dormindo'   latência alta / perdas, sem vídeo → NÃO é offline
    'acordando'  latência acabou de cair → alguém passou! (dispara o
                 callback de despertar para o RRFS conectar e gravar já)
    'acordada'   vídeo chegando normalmente
    'offline'    sem NENHUMA resposta de ping por muito tempo (a câmera
                 realmente sumiu: sem bateria, fora do Wi-Fi...)

Os limiares se ajustam sozinhos: o monitor aprende a latência típica
da câmera dormindo e considera "acordou" quando a latência cai para
menos da metade dela. Valores iniciais por variável de ambiente:

    RRFS_SOLAR_LIMIAR_MS     latência (ms) acima da qual = dormindo (120)
    RRFS_SOLAR_OFFLINE_S     segundos sem ping algum p/ virar offline (120)
"""

import os
import re
import time
import shutil
import socket
import logging
import threading
import subprocess
from collections import deque
from typing import Callable, Dict, Optional

logger = logging.getLogger('RRFS.energia')

def _env_float(nome: str, padrao: float) -> float:
    try:
        return float(os.environ.get(nome, padrao))
    except ValueError:
        return padrao


LIMIAR_ALTO_MS   = _env_float('RRFS_SOLAR_LIMIAR_MS', 120.0)
LIMIAR_MIN_MS    = 25.0     # piso: abaixo disso sempre conta como "rápido"
OFFLINE_APOS_S   = _env_float('RRFS_SOLAR_OFFLINE_S', 120.0)
ACORDANDO_MAX_S  = 60.0     # tempo máx. em 'acordando' sem vídeo chegar
INTERVALO_DORME  = 0.7      # ping a cada 0,7 s enquanto dorme (acordar rápido)
INTERVALO_ACORDA = 2.0      # ping a cada 2 s com a câmera acordada
CONFIRMACOES     = 2        # amostras rápidas seguidas p/ confirmar o despertar
PING_TIMEOUT_S   = 1

_PING_BIN = shutil.which('ping')
_RE_TEMPO = re.compile(r'time[=<]\s*([\d.,]+)\s*ms', re.IGNORECASE)


def medir_latencia_ms(ip: str, porta_tcp: int = 0) -> Optional[float]:
    """
    Mede a latência até a câmera (ms). None = sem resposta.
    Usa o 'ping' do sistema (ICMP). Se não existir, tenta um connect TCP.
    """
    if _PING_BIN:
        try:
            r = subprocess.run(
                [_PING_BIN, '-n', '-c', '1', '-W', str(PING_TIMEOUT_S), ip],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                timeout=PING_TIMEOUT_S + 2
            )
            if r.returncode == 0:
                m = _RE_TEMPO.search(r.stdout.decode(errors='ignore'))
                if m:
                    return float(m.group(1).replace(',', '.'))
            return None
        except Exception:
            return None

    # Fallback sem 'ping' instalado: tempo do handshake TCP.
    # (porta fechada que RECUSA a conexão também prova que o host respondeu)
    if not porta_tcp:
        return None
    t0 = time.perf_counter()
    try:
        s = socket.create_connection((ip, porta_tcp), timeout=PING_TIMEOUT_S)
        s.close()
    except ConnectionRefusedError:
        pass
    except Exception:
        return None
    return (time.perf_counter() - t0) * 1000.0


class MonitorEnergia:
    """Uma thread por câmera solar."""

    def __init__(self, cam_id: int, ip: str,
                 stream_online: Callable[[], bool],
                 ao_acordar: Callable[[float], None],
                 porta_tcp: int = 0):
        self.cam_id        = cam_id
        self.ip            = ip
        self.porta_tcp     = porta_tcp
        self._stream_online = stream_online
        self._ao_acordar   = ao_acordar

        self.estado        = 'dormindo'   # ver docstring do módulo
        self.rtt_ms: Optional[float] = None
        self.sono_ref: Optional[float] = None   # latência típica dormindo
        self.acordada_ref: Optional[float] = None
        self.ultimo_ping_ok = time.time()
        self.acordou_em    = 0.0

        self._amostras     = deque(maxlen=10)
        self._rapidos_seq  = 0
        self._armado       = True     # só dispara de novo após voltar a dormir
        self._ativo        = True
        self._thread       = threading.Thread(
            target=self._loop, daemon=True, name=f'solar-ping-{cam_id}'
        )
        self._thread.start()
        logger.info(f"[Cam {cam_id}] 🔋 Monitor solar iniciado ({ip}).")

    # ── controle ──────────────────────────────────────────────────────
    def parar(self):
        self._ativo = False

    def info(self) -> Dict:
        return {
            'estado'    : self.estado,
            'latencia'  : None if self.rtt_ms is None else round(self.rtt_ms, 1),
            'sono_ref'  : None if self.sono_ref is None else round(self.sono_ref, 1),
        }

    # ── lógica ────────────────────────────────────────────────────────
    def _limite_acordar(self) -> float:
        lim = LIMIAR_ALTO_MS
        if self.sono_ref:
            lim = min(lim, 0.5 * self.sono_ref)
        return max(lim, LIMIAR_MIN_MS)

    def _loop(self):
        while self._ativo:
            rtt = medir_latencia_ms(self.ip, self.porta_tcp)
            agora = time.time()
            self.rtt_ms = rtt
            self._amostras.append(rtt)
            if rtt is not None:
                self.ultimo_ping_ok = agora

            try:
                self._atualizar(rtt, agora)
            except Exception as e:
                logger.debug(f"[Cam {self.cam_id}] monitor solar: {e}")

            espera = INTERVALO_ACORDA if self.estado == 'acordada' \
                     else INTERVALO_DORME
            # dorme em fatias curtas para encerrar rápido
            fim = time.time() + espera
            while self._ativo and time.time() < fim:
                time.sleep(0.1)

    def _atualizar(self, rtt: Optional[float], agora: float):
        # 1) Vídeo chegando → acordada (aprende a latência "acordada")
        if self._stream_online():
            if self.estado != 'acordada':
                logger.info(f"[Cam {self.cam_id}] ☀️ Câmera solar ACORDADA "
                            f"(vídeo ativo).")
            self.estado = 'acordada'
            self._rapidos_seq = 0
            if rtt is not None:
                self.acordada_ref = rtt if self.acordada_ref is None \
                    else 0.8 * self.acordada_ref + 0.2 * rtt
            return

        # Saiu do ar (vídeo parou): volta a avaliar do zero
        if self.estado == 'acordada':
            self.estado = 'dormindo'
            self._armado = False  # espera a latência subir antes de rearmar
            logger.info(f"[Cam {self.cam_id}] 💤 Vídeo parou — avaliando "
                        f"se a câmera voltou a dormir...")

        rapido = rtt is not None and rtt <= self._limite_acordar()

        if not rapido:
            self._rapidos_seq = 0
            self._armado = True            # latência alta/perda → rearmado
            if rtt is not None:
                # aprende a latência típica de quando está dormindo
                self.sono_ref = rtt if self.sono_ref is None \
                    else 0.85 * self.sono_ref + 0.15 * rtt
            if self.estado == 'acordando' and \
               agora - self.acordou_em > ACORDANDO_MAX_S:
                self.estado = 'dormindo'
            if (agora - self.ultimo_ping_ok) > OFFLINE_APOS_S:
                if self.estado != 'offline':
                    logger.warning(f"[Cam {self.cam_id}] ✕ Sem resposta de "
                                   f"ping há {OFFLINE_APOS_S:.0f}s → OFFLINE.")
                self.estado = 'offline'
            elif self.estado not in ('acordando',):
                self.estado = 'dormindo'
            return

        # latência baixa
        self._rapidos_seq += 1
        if self.estado == 'acordando':
            # espera o vídeo chegar; se demorar demais, desiste
            if agora - self.acordou_em > ACORDANDO_MAX_S:
                self.estado = 'offline'   # ping bom mas sem vídeo: problema
            return

        if self._rapidos_seq >= CONFIRMACOES and self._armado:
            self._armado = False
            self.estado = 'acordando'
            self.acordou_em = agora
            logger.info(
                f"[Cam {self.cam_id}] ⚡ DESPERTAR detectado · latência "
                f"{rtt:.0f}ms (dormindo ≈ "
                f"{(self.sono_ref or 0):.0f}ms) → conectando agora!"
            )
            try:
                self._ao_acordar(rtt)
            except Exception as e:
                logger.error(f"[Cam {self.cam_id}] callback despertar: {e}")
        elif self.estado == 'offline' and not self._armado:
            # ping bom, mas já tínhamos disparado e o vídeo não veio
            pass
