#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
RRFS Cameras - Módulo de Streaming
Captura RTSP · Detecção de Movimento com Zona (ROI) · Dia/Noite · Gravação
+ Inteligência Artificial (YOLOv8 em CPU) + Reconhecimento Facial
+ Integração PTZ · Câmeras SOLARES (economia de energia) · 24h/7

═══════════════════════════════════════════════════════════════════════
NOVO v4 — CÂMERAS SOLARES (iCSee/XMeye a bateria)
═══════════════════════════════════════════════════════════════════════
Câmera solar dorme (só o Wi-Fi fica ligado). Dormir NÃO é estar offline.
  • Um MonitorEnergia (modulos/energia_solar.py) faz ping contínuo:
    latência alta = dormindo · latência despencou = acordou.
  • Dormindo, o stream NÃO fica tentando conectar à toa; ele espera o
    sinal de despertar. Ao acordar, conecta NA HORA (retry de 0,7 s) —
    antes, após várias falhas, esperava até 30 s e perdia o evento.
  • Ao conectar após um despertar começa uma GRAVAÇÃO PROVISÓRIA em RAM
    (frames em JPEG, ~25 KB cada). A IA analisa; se confirmar o evento,
    tudo que está na RAM vira o início do vídeo; se não, é descartado
    (falso alarme). Câmera que acorda quase sempre = alguém passou.
  • A tela mostra "DORMINDO" / "ACORDANDO" em vez de "OFFLINE".

NOVO v4 — GRAVAÇÃO SEM CORTES
  • O fim do evento agora é decidido por TEMPO (não por contagem de
    frames) e, com IA ligada, só encerra depois que a IA confirmar a
    saída em vários resultados seguidos (3). Se a IA piscar por um
    frame, a gravação continua.
  • Arquivos muito longos viram segmentos contínuos a cada 30 min.
  • FPS real da câmera é medido (antes o vídeo era gravado a 10 fps
    fixos mesmo que a câmera enviasse 15-25 → vídeo acelerado).
  • Conversão H.264 + áudio + banco rodam em THREAD separada — a
    captura nunca mais para (antes travava até 90 s no ffmpeg).

NOVO v4 — SOMENTE CPU
  • Detecção de movimento a cada 2 frames; IA com intervalo adaptativo
    (rápida quando há atividade, lenta quando a cena está parada).
  • Filtro temporal: precisa de 2 detecções em 3 para INICIAR gravação
    (reduz falso positivo de sombra/inseto), 1 para MANTER.
  • Watermark só processa a faixa do texto (não o frame inteiro).
"""

import cv2
import re
import tempfile
import threading
import logging
import time
import gc
import os
import json
import shutil
import subprocess
import numpy as np
from collections import deque
from typing   import Dict, List, Optional
from datetime import datetime

from flask            import Blueprint, Response
from flask_login      import login_required
from modulos.database import get_conexao
from modulos.go2rtc_ponte import registrar_camera_dvrip, is_dvrip
from modulos.energia_solar import MonitorEnergia
from modulos           import ia_deteccao

logger       = logging.getLogger('RRFS.streaming')
streaming_bp = Blueprint('streaming', __name__)

# ── Configurações gerais ──────────────────────────────────────────────────
FRAME_WIDTH   = 640
FRAME_HEIGHT  = 360
JPEG_QUALITY  = 70
RECONECT_WAIT = 5
MAX_FALHAS    = 10
FRAME_SKIP    = 2          # stream web: 1 a cada 2 frames
OPEN_TIMEOUT_MS = 6000     # abrir RTSP
READ_TIMEOUT_MS = 8000     # ler frame (câmera dormiu = detecta em ≤ 8 s)

# ── Detecção de movimento / gravação ──────────────────────────────────────
MOTION_SKIP          = 2        # MOG2 a cada N frames (poupa CPU)
MOTION_WARMUP        = 20
NIGHT_LUMA_THRESHOLD = 60
FPS_PADRAO           = 12.0
PRE_ROLL_S           = 3.0      # segundos de vídeo ANTES do gatilho
PRE_ROLL_MAX_FRAMES  = 45
POS_EVENTO_S         = 8.0      # sobra após o último "ativo" (com IA)
POS_EVENTO_SEM_IA_S  = 12.0     # idem, sem IA (só movimento)
POS_EVENTO_MAX_S     = 90.0     # teto de espera pela confirmação da IA
SAIDA_IA_CONFIRMACOES = 3       # resultados "vazios" seguidos p/ encerrar
MAX_SEGMENTO_S       = 1800     # segmenta (sem perder frame) a cada 30 min

# ── Configurações de IA ────────────────────────────────────────────────────
IA_MIN_INTERVALO      = 0.8     # intervalo com atividade
IA_INTERVALO_OCIOSO   = 2.5     # intervalo com a cena parada (poupa CPU)
IA_ATIVA_JANELA_S     = 15.0    # "atividade recente" = nos últimos 15 s
IA_VALIDADE_S         = 4.0     # idade máxima de um resultado ainda válido
IA_CONFIRMA_JANELA    = 3
IA_CONFIRMA_MIN       = 2       # 2 de 3 para iniciar
COOLDOWN_SALVAR_ROSTO = 20

# ── Câmeras solares ───────────────────────────────────────────────────────
SOLAR_SONDA_S         = 30.0    # sonda de conexão mesmo "dormindo" (segurança)
SOLAR_RETRY_S         = 0.7     # retry rápido durante o despertar
SOLAR_PROV_TIMEOUT_S  = 25.0    # tempo p/ a IA confirmar o evento
SOLAR_PROV_MAX_FRAMES = 900

# ── Watermark ─────────────────────────────────────────────────────────────
WATERMARK_TITULO = "RRFS Cameras"

# ── Áudio (captura paralela via FFmpeg) ────────────────────────────────────
AUDIO_TAMANHO_MINIMO_BYTES = 2048
AUDIO_STOP_TIMEOUT         = 5

_CARACTERES_INVALIDOS_PASTA = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

# Conversões H.264 simultâneas (limita CPU quando várias câmeras gravam)
_SEM_CONVERSAO = threading.Semaphore(2)

# ── Detecta FFmpeg ────────────────────────────────────────────────────────
_FFMPEG_PATH = shutil.which('ffmpeg')
_FFMPEG_OK   = _FFMPEG_PATH is not None

if _FFMPEG_OK:
    logger.info(f"FFmpeg encontrado: {_FFMPEG_PATH}")
else:
    logger.warning("FFmpeg NÃO encontrado! Instale com: sudo apt install ffmpeg")


class StreamCamera:
    """
    Captura RTSP, movimento (ROI), IA, PTZ, câmeras solares e gravação de
    eventos com watermark + áudio, em subpastas Câmera/Data.
    Thread-safe · sem vazamento de memória · 100% CPU.
    """

    def __init__(self, cam_id: int, nome: str, url: str,
                 gravar: bool = False, sensibilidade: int = 50,
                 gravacoes_path: str = '', thumbs_path: str = '',
                 rostos_path: str = '',
                 zona_pontos: str = '', transporte: str = 'auto',
                 ia_ativa: bool = False,
                 detectar_pessoa: bool = True,
                 detectar_veiculo: bool = False,
                 detectar_animal: bool = False,
                 reconhecimento_facial: bool = False,
                 confianca_minima: float = 0.5,
                 modo_gravacao: str = 'movimento',
                 pessoa_alvo_id: Optional[int] = None,
                 ip: str = '', camera_solar: bool = False,
                 porta: int = 0):

        self.cam_id         = cam_id
        self.nome           = nome
        self.url            = url
        self.ip             = ip
        self.porta          = porta
        self.online         = False
        self.ativo          = True
        self.gravar         = gravar
        self.sensibilidade  = sensibilidade
        self.gravacoes_path = gravacoes_path
        self.thumbs_path    = thumbs_path
        self.rostos_path    = rostos_path
        self.transporte     = transporte

        self.db_path = os.path.join(
            os.path.dirname(self.gravacoes_path), 'config', 'sistema.db'
        )
        self._pasta_camera = self._nome_pasta_camera()

        # ── IA ──────────────────────────────────────────────────────────
        self.ia_ativa              = ia_ativa
        self.detectar_pessoa       = detectar_pessoa
        self.detectar_veiculo      = detectar_veiculo
        self.detectar_animal       = detectar_animal
        self.reconhecimento_facial = reconhecimento_facial
        self.confianca_minima      = confianca_minima
        self.modo_gravacao         = modo_gravacao
        self.pessoa_alvo_id        = pessoa_alvo_id

        self._ia_ultima_execucao = 0.0
        self._ia_ultimo_resultado: Optional[dict] = None
        self._ia_ultimo_envio = 0.0
        self._ia_ocupada      = False
        self._ia_frame        : Optional[np.ndarray] = None
        self._ia_frame_lock   = threading.Lock()
        self._ia_evento       = threading.Event()
        self._ia_thread       : Optional[threading.Thread] = None
        self._ia_hist = {c: deque(maxlen=IA_CONFIRMA_JANELA)
                         for c in ('pessoa', 'veiculo', 'animal')}
        self._ia_neg_seq        = 0      # resultados seguidos SEM nada
        self._ia_ultimo_positivo = 0.0
        self._raw_lock        = threading.Lock()
        self._ultimo_raw      : Optional[np.ndarray] = None
        self._rostos_cooldown: Dict[str, float] = {}

        self.ptz_em_movimento = False

        # ── Zona ────────────────────────────────────────────────────────
        self._zona_pontos : List                 = self._parse_zona(zona_pontos)
        self._zona_mascara: Optional[np.ndarray] = None
        self._build_mascara()

        # ── Stream web ──────────────────────────────────────────────────
        self._lock       = threading.Lock()
        self._frame_jpeg : Optional[bytes]            = None
        self._thread     : Optional[threading.Thread] = None
        self._falhas     = 0

        # ── MOG2 ────────────────────────────────────────────────────────
        self._mog2         : Optional[cv2.BackgroundSubtractorMOG2] = None
        self._mog2_warmup  = 0
        self._modo_noturno = False
        self._movimento_cache = False
        self._ultimo_movimento = 0.0

        # ── FPS real ────────────────────────────────────────────────────
        self._fps_real = FPS_PADRAO
        self._t_frame_ant = 0.0

        # ── Gravação ────────────────────────────────────────────────────
        self._frames_buffer : deque = deque(maxlen=PRE_ROLL_MAX_FRAMES)
        self._recording            = False
        self._video_writer         = None
        self._evento_path          = ''
        self._evento_rel_dir       = ''
        self._evento_frames        = 0
        self._evento_fps           = int(FPS_PADRAO)
        self._evento_objetos       : set = set()
        self._evento_pessoas       : set = set()
        self._evento_inicio_dt     : Optional[datetime] = None
        self._seg_inicio           = 0.0
        self._ultimo_ativo         = 0.0
        self._audio_offset         = 0.0
        self._finalizadores        : List[threading.Thread] = []

        # ── Áudio paralelo ──────────────────────────────────────────────
        self._audio_process   : Optional[subprocess.Popen] = None
        self._audio_temp_path : str = ''

        # ── Câmera SOLAR ────────────────────────────────────────────────
        self.camera_solar   = False
        self._monitor       : Optional[MonitorEnergia] = None
        self._wake_evt      = threading.Event()
        self._acordou_em    = 0.0
        self._prov_ativo    = False
        self._prov_frames   : List[bytes] = []
        self._prov_t0       = 0.0
        self._prov_dt       : Optional[datetime] = None
        self._base_offline  : Optional[np.ndarray] = None
        self._cache_off     : Dict[str, bytes] = {}

        # Debug
        self._frame_count    = 0
        self._last_log_frame = 0

        self.atualizar_solar(camera_solar, ip)

        self._iniciar_thread()
        self._ia_thread = threading.Thread(
            target=self._loop_ia, name=f"ia-{self.cam_id}", daemon=True
        )
        self._ia_thread.start()
        logger.info(
            f"[Cam {self.cam_id}] Inicializada · gravar={self.gravar} "
            f"sensib={self.sensibilidade}% transporte={self.transporte} "
            f"zona={'SIM' if self._zona_pontos else 'NÃO'} "
            f"IA={'ATIVA' if self.ia_ativa else 'inativa'} "
            f"modo_gravacao={self.modo_gravacao} "
            f"solar={'SIM' if self.camera_solar else 'não'} "
            f"pasta='{self._pasta_camera}' "
            f"ffmpeg={'OK' if _FFMPEG_OK else 'AUSENTE'}"
        )

    # ═══════════════════════════════════════════════════════════════════
    #  Utilidades
    # ═══════════════════════════════════════════════════════════════════
    def _nome_pasta_camera(self) -> str:
        nome = (self.nome or '').strip()
        nome = _CARACTERES_INVALIDOS_PASTA.sub('_', nome)
        nome = nome.strip('. ')
        if not nome:
            nome = f"camera_{self.cam_id}"
        return nome

    @staticmethod
    def _juntar_rel(*partes: str) -> str:
        limpos = [p.strip('/\\') for p in partes if p]
        return '/'.join(limpos)

    def _parse_zona(self, zona_str: str) -> List:
        if not zona_str:
            return []
        try:
            pts = json.loads(zona_str)
            if isinstance(pts, list) and len(pts) >= 3:
                return pts
        except Exception:
            pass
        return []

    def _build_mascara(self):
        self._zona_mascara = None
        if len(self._zona_pontos) >= 3:
            mascara = np.zeros((FRAME_HEIGHT, FRAME_WIDTH), dtype=np.uint8)
            pts = np.array(self._zona_pontos, dtype=np.int32)
            cv2.fillPoly(mascara, [pts], 255)
            self._zona_mascara = mascara
            logger.info(f"[Cam {self.cam_id}] Zona definida "
                        f"com {len(self._zona_pontos)} pontos.")

    def atualizar_zona(self, zona_pontos: str):
        self._zona_pontos = self._parse_zona(zona_pontos)
        self._build_mascara()
        self._resetar_mog2()
        logger.info(f"[Cam {self.cam_id}] Zona atualizada em tempo real.")

    def _filtro_ia_ativo(self) -> bool:
        """A IA está filtrando o que vira evento? (há o que confirmar)"""
        return bool(self.ia_ativa and (
            self.modo_gravacao == 'pessoa_especifica' or
            self.detectar_pessoa or self.detectar_veiculo or
            self.detectar_animal))

    # ═══════════════════════════════════════════════════════════════════
    #  MOG2
    # ═══════════════════════════════════════════════════════════════════
    def _criar_mog2(self):
        var_max, var_min = 200.0, 16.0
        ratio      = (self.sensibilidade - 10) / 90.0
        var_thresh = int(var_max - ratio * (var_max - var_min))
        var_thresh = max(int(var_min), min(int(var_max), var_thresh))
        self._mog2 = cv2.createBackgroundSubtractorMOG2(
            history=200, varThreshold=var_thresh, detectShadows=False
        )
        self._mog2_warmup = 0
        logger.info(f"[Cam {self.cam_id}] MOG2 criado · "
                    f"varThreshold={var_thresh} (sensib={self.sensibilidade}%)")

    def _resetar_mog2(self):
        self._criar_mog2()

    def marcar_ptz_movimento(self, em_movimento: bool):
        self.ptz_em_movimento = em_movimento
        if not em_movimento:
            self._resetar_mog2()

    # ═══════════════════════════════════════════════════════════════════
    #  Watermark (só a faixa do texto — bem mais barato que o frame todo)
    # ═══════════════════════════════════════════════════════════════════
    def _desenhar_watermark(self, frame: np.ndarray) -> np.ndarray:
        agora = datetime.now()
        texto = f"{WATERMARK_TITULO}   {agora.strftime('%d/%m/%Y %H:%M:%S')}"
        fonte, escala, espessura = cv2.FONT_HERSHEY_SIMPLEX, 0.48, 1

        h, w = frame.shape[:2]
        (tw, th), baseline = cv2.getTextSize(texto, fonte, escala, espessura)
        x, y = 8, h - 10

        x0, y0 = max(0, x - 5), max(0, y - th - 6)
        x1, y1 = min(w, x + tw + 5), min(h, y + baseline + 4)
        if x1 > x0 and y1 > y0:
            frame[y0:y1, x0:x1] = cv2.convertScaleAbs(
                frame[y0:y1, x0:x1], alpha=0.55
            )
        cv2.putText(frame, texto, (x + 1, y + 1), fonte, escala,
                    (0, 0, 0), espessura + 1, cv2.LINE_AA)
        cv2.putText(frame, texto, (x, y), fonte, escala,
                    (255, 255, 255), espessura, cv2.LINE_AA)
        return frame

    def _desenhar_deteccoes(self, frame: np.ndarray,
                            resultado_ia: Optional[dict]) -> np.ndarray:
        if not resultado_ia:
            return frame
        try:
            pessoas_por_bbox = {
                tuple(p['bbox']): p
                for p in resultado_ia.get('pessoas_identificadas', [])
            }
            for obj in resultado_ia.get('objetos', []):
                x1, y1, x2, y2 = obj['bbox']
                bbox_key = tuple(obj['bbox'])

                if obj['tipo'] == 'pessoa' and bbox_key in pessoas_por_bbox:
                    info  = pessoas_por_bbox[bbox_key]
                    nome  = info.get('nome', 'Desconhecido')
                    cor   = (0, 220, 0) if info.get('pessoa_id') else (0, 140, 255)
                    label = nome
                    if info.get('confianca'):
                        label += f" {info['confianca']:.0f}%"
                else:
                    cor   = (255, 170, 0)
                    label = f"{obj['tipo']} {obj['confianca']*100:.0f}%"

                cv2.rectangle(frame, (x1, y1), (x2, y2), cor, 2)
                (tw, th), _ = cv2.getTextSize(
                    label, cv2.FONT_HERSHEY_SIMPLEX, 0.45, 1)
                ty = max(th + 8, y1)
                cv2.rectangle(frame, (x1, ty - th - 8),
                              (x1 + tw + 6, ty), cor, -1)
                cv2.putText(frame, label, (x1 + 3, ty - 5),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.45,
                            (0, 0, 0), 1, cv2.LINE_AA)
        except Exception as e:
            logger.error(f"[Cam {self.cam_id}] Erro ao desenhar detecções: {e}")
        return frame

    # ═══════════════════════════════════════════════════════════════════
    #  CÂMERA SOLAR
    # ═══════════════════════════════════════════════════════════════════
    def atualizar_solar(self, solar: bool, ip: str = ''):
        """Liga/desliga o modo solar em tempo real (sem reconectar)."""
        if ip:
            self.ip = ip
        solar = bool(solar and self.ip)
        if solar and self._monitor is None:
            self._monitor = MonitorEnergia(
                self.cam_id, self.ip,
                stream_online=lambda: self.online,
                ao_acordar=self.sinal_despertar,
                porta_tcp=int(self.porta or 0),
            )
        elif not solar and self._monitor is not None:
            self._monitor.parar()
            self._monitor = None
            self._wake_evt.set()
            self._descartar_provisorio("modo solar desativado")
        self.camera_solar = solar

    def sinal_despertar(self, rtt_ms: float):
        """Chamado pelo MonitorEnergia quando a latência despenca."""
        self._acordou_em = time.time()
        self._wake_evt.set()

    def _solar_dormindo(self) -> bool:
        return self._monitor is not None and \
               self._monitor.estado == 'dormindo'

    def estado_energia(self) -> str:
        """'online' | 'dormindo' | 'acordando' | 'offline'"""
        if self.online:
            return 'online'
        if self._monitor is not None:
            est = self._monitor.estado
            if est in ('dormindo', 'acordando'):
                return est
            if est == 'acordada':      # vídeo ainda não chegou
                return 'acordando'
        return 'offline'

    # ── Gravação provisória (RAM) ───────────────────────────────────────
    def _iniciar_provisorio(self):
        self._prov_ativo  = True
        self._prov_frames = []
        self._prov_t0     = time.time()
        self._prov_dt     = datetime.now()
        self._ia_neg_seq  = 0
        self._ultimo_ativo = self._prov_t0
        self._iniciar_captura_audio()
        logger.info(f"[Cam {self.cam_id}] 🔋 Câmera solar acordou → gravando "
                    f"na RAM até a IA confirmar o evento...")

    def _descartar_provisorio(self, motivo: str):
        if not self._prov_ativo:
            return
        n = len(self._prov_frames)
        self._prov_ativo = False
        self._prov_frames = []
        self._parar_audio_async(self._audio_process)
        self._remover_arquivo(self._audio_temp_path)
        self._audio_process, self._audio_temp_path = None, ''
        logger.info(f"[Cam {self.cam_id}] 🗑️ Gravação provisória descartada "
                    f"({n} frames) · {motivo}")

    def _confirmar_provisorio(self, resultado_ia: Optional[dict]):
        jpegs = self._prov_frames
        dt    = self._prov_dt
        self._prov_ativo  = False
        self._prov_frames = []
        logger.info(f"[Cam {self.cam_id}] ✅ Evento CONFIRMADO · "
                    f"{len(jpegs)} frames da RAM viram o início do vídeo.")

        def _gerar():
            for b in jpegs:
                f = cv2.imdecode(np.frombuffer(b, np.uint8), cv2.IMREAD_COLOR)
                if f is not None:
                    yield f

        self._iniciar_gravacao(preload=_gerar(), audio_ja=True, inicio_dt=dt)
        self._ultimo_ativo = time.time()
        if resultado_ia:
            for obj in resultado_ia.get('objetos', []):
                self._evento_objetos.add(obj['tipo'])

    def _gerenciar_provisorio(self, frame: np.ndarray, deve_gravar: bool,
                              resultado_ia: Optional[dict]):
        ok, buf = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, 80])
        if ok:
            self._prov_frames.append(buf.tobytes())

        # Sem filtro de IA o próprio despertar É o evento.
        if (not self._filtro_ia_ativo()) or deve_gravar:
            self._confirmar_provisorio(resultado_ia)
            return

        if (time.time() - self._prov_t0 > SOLAR_PROV_TIMEOUT_S or
                len(self._prov_frames) >= SOLAR_PROV_MAX_FRAMES):
            self._descartar_provisorio("IA não confirmou pessoa/objeto "
                                       "(falso alarme)")

    # ── Frame mostrado quando a câmera não tem vídeo ────────────────────
    def _guardar_base_offline(self):
        with self._lock:
            jpg = self._frame_jpeg
        base = None
        if jpg:
            try:
                img = cv2.imdecode(np.frombuffer(jpg, np.uint8),
                                   cv2.IMREAD_COLOR)
                if img is not None:
                    base = cv2.convertScaleAbs(img, alpha=0.35)
            except Exception:
                base = None
        self._base_offline = base
        self._cache_off.clear()

    def _montar_frame_estado(self, estado: str) -> bytes:
        titulos = {
            'dormindo' : ('DORMINDO',   'Modo economia de energia (solar)', (255, 190, 80)),
            'acordando': ('ACORDANDO',  'Conectando ao video...',           (80, 220, 255)),
            'offline'  : ('OFFLINE',    'Sem resposta da camera',           (60, 60, 220)),
        }
        t, sub, cor = titulos.get(estado, titulos['offline'])
        img = self._base_offline.copy() if self._base_offline is not None \
              else np.zeros((FRAME_HEIGHT, FRAME_WIDTH, 3), np.uint8)
        (tw, _), _ = cv2.getTextSize(t, cv2.FONT_HERSHEY_SIMPLEX, 1.3, 2)
        cv2.putText(img, t, ((FRAME_WIDTH - tw) // 2, 170),
                    cv2.FONT_HERSHEY_SIMPLEX, 1.3, cor, 2, cv2.LINE_AA)
        (sw, _), _ = cv2.getTextSize(sub, cv2.FONT_HERSHEY_SIMPLEX, 0.6, 1)
        cv2.putText(img, sub, ((FRAME_WIDTH - sw) // 2, 205),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.6, (200, 200, 200), 1,
                    cv2.LINE_AA)
        if self._monitor and self._monitor.rtt_ms is not None:
            lat = f"ping {self._monitor.rtt_ms:.0f} ms"
            cv2.putText(img, lat, (10, 25), cv2.FONT_HERSHEY_SIMPLEX, 0.5,
                        (160, 160, 160), 1, cv2.LINE_AA)
        ok, buf = cv2.imencode('.jpg', img, [cv2.IMWRITE_JPEG_QUALITY, 60])
        return buf.tobytes() if ok else b''

    # ═══════════════════════════════════════════════════════════════════
    #  Thread principal de captura
    # ═══════════════════════════════════════════════════════════════════
    def _iniciar_thread(self):
        self._thread = threading.Thread(
            target=self._loop_captura, name=f"stream-{self.cam_id}",
            daemon=True
        )
        self._thread.start()

    def _ia_intervalo(self, agora: float) -> float:
        ativo = (self._recording or self._prov_ativo or
                 (agora - self._ultimo_movimento) < IA_ATIVA_JANELA_S or
                 (agora - self._ia_ultimo_positivo) < IA_ATIVA_JANELA_S)
        return IA_MIN_INTERVALO if ativo else IA_INTERVALO_OCIOSO

    def _loop_captura(self):
        while self.ativo:
            cap = None
            try:
                # Câmera solar dormindo: NÃO fica tentando conectar à toa.
                if self._solar_dormindo():
                    self._wake_evt.wait(SOLAR_SONDA_S)
                    self._wake_evt.clear()
                    if not self.ativo:
                        break

                self._criar_mog2()
                cap = self._conectar()
                if cap is None:
                    self._aguardar_reconexao()
                    continue

                self._falhas      = 0
                self.online       = True
                self._frame_count = 0
                self._last_log_frame = 0
                self._t_frame_ant = 0.0
                self._cache_off.clear()
                self._wake_evt.clear()
                logger.info(f"[Cam {self.cam_id}] ✓ Conectado: {self.nome}")

                if self._monitor is not None and self.gravar:
                    self._iniciar_provisorio()

                count = 0
                while self.ativo:
                    ret, frame = cap.read()
                    if not ret:
                        logger.warning(f"[Cam {self.cam_id}] Frame perdido.")
                        break

                    t_now = time.time()
                    count += 1
                    self._frame_count += 1

                    # FPS real (média móvel)
                    if self._t_frame_ant:
                        dt = t_now - self._t_frame_ant
                        if 0.01 < dt < 1.0:
                            self._fps_real = min(30.0, max(
                                5.0, 0.95 * self._fps_real + 0.05 / dt))
                    self._t_frame_ant = t_now

                    with self._raw_lock:
                        self._ultimo_raw = frame

                    frame_res = cv2.resize(frame, (FRAME_WIDTH, FRAME_HEIGHT))

                    # ── Movimento (a cada MOTION_SKIP frames) ──────────
                    movimento = False
                    if (self.gravar or self.ia_ativa) and \
                       not self.ptz_em_movimento:
                        if count % MOTION_SKIP == 0:
                            self._movimento_cache = \
                                self._detectar_movimento(frame_res)
                        movimento = self._movimento_cache
                        if movimento:
                            self._ultimo_movimento = t_now

                    # ── IA (thread própria, intervalo adaptativo) ──────
                    resultado_ia = None
                    if self.ia_ativa and not self.ptz_em_movimento:
                        if (not self._ia_ocupada and
                                t_now - self._ia_ultimo_envio >=
                                self._ia_intervalo(t_now)):
                            with self._ia_frame_lock:
                                self._ia_frame = frame.copy()
                            self._ia_ultimo_envio = t_now
                            self._ia_evento.set()
                        resultado_ia = self._ia_resultado_valido()

                    deve_gravar = self._avaliar_gravacao(movimento,
                                                         resultado_ia)

                    # ── Gravação ───────────────────────────────────────
                    if self.gravar:
                        frame_grav = frame_res.copy()
                        if resultado_ia:
                            self._desenhar_deteccoes(frame_grav, resultado_ia)
                        self._desenhar_watermark(frame_grav)
                        if self._prov_ativo:
                            self._gerenciar_provisorio(
                                frame_grav, deve_gravar, resultado_ia)
                        else:
                            self._gerenciar_gravacao(
                                frame_grav, deve_gravar, resultado_ia)
                        del frame_grav

                    # ── Stream web ─────────────────────────────────────
                    if count % FRAME_SKIP == 0:
                        frame_vis = frame_res.copy()
                        self._desenhar_zona(frame_vis)
                        if resultado_ia:
                            self._desenhar_deteccoes(frame_vis, resultado_ia)
                        self._desenhar_watermark(frame_vis)
                        ok, buf = cv2.imencode(
                            '.jpg', frame_vis,
                            [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY])
                        if ok:
                            with self._lock:
                                self._frame_jpeg = buf.tobytes()
                            del buf
                        del frame_vis

                    del frame, frame_res
                    if count % 500 == 0:
                        gc.collect()

            except Exception as e:
                logger.error(f"[Cam {self.cam_id}] Erro no loop: {e}",
                             exc_info=True)
            finally:
                self.online = False
                self._descartar_provisorio("stream encerrado")
                self._finalizar_gravacao()
                if self._monitor is not None:
                    self._guardar_base_offline()
                if cap:
                    cap.release()
                    cap = None

            if self.ativo:
                self._aguardar_reconexao()

        logger.info(f"[Cam {self.cam_id}] Thread encerrada.")

    # ═══════════════════════════════════════════════════════════════════
    #  Worker de IA
    # ═══════════════════════════════════════════════════════════════════
    def _ia_resultado_valido(self) -> Optional[dict]:
        r = self._ia_ultimo_resultado
        if r is not None and \
           (time.time() - self._ia_ultima_execucao) <= IA_VALIDADE_S:
            return r
        return None

    def _filtro_temporal(self, res: dict) -> dict:
        """
        2 detecções em 3 para INICIAR (ignora sombra/inseto de 1 frame);
        1 detecção basta para MANTER uma gravação/provisório em curso.
        Também conta quantos resultados seguidos vieram vazios — usado
        para confirmar que o alvo realmente saiu antes de cortar o vídeo.
        """
        sustentando = self._recording or self._prov_ativo
        algum = False
        for cat in ('pessoa', 'veiculo', 'animal'):
            chave = f'tem_{cat}'
            raw   = bool(res.get(chave))
            h     = self._ia_hist[cat]
            h.append(raw)
            algum = algum or raw
            res[chave] = raw and (sustentando or sum(h) >= IA_CONFIRMA_MIN)
        if algum:
            self._ia_neg_seq = 0
            self._ia_ultimo_positivo = time.time()
        else:
            self._ia_neg_seq += 1
        return res

    def _loop_ia(self):
        while self.ativo:
            if not self._ia_evento.wait(timeout=0.5):
                continue
            self._ia_evento.clear()
            if not self.ativo:
                break
            with self._ia_frame_lock:
                frame = self._ia_frame
                self._ia_frame = None
            if frame is None or not self.ia_ativa:
                continue
            self._ia_ocupada = True
            try:
                h, w = frame.shape[:2]
                bruto = self._processar_ia(frame)
                res   = self._escalar_resultado(bruto, w, h)
                res   = self._filtro_temporal(res)
                self._ia_ultimo_resultado = res
                self._ia_ultima_execucao  = time.time()
                if res.get('pessoas_identificadas'):
                    self._processar_rostos_detectados(
                        res['pessoas_identificadas'])
            except Exception as e:
                logger.error(f"[Cam {self.cam_id}] Erro no worker de IA: {e}",
                             exc_info=True)
            finally:
                self._ia_ocupada = False
                del frame

    def get_frame_limpo(self) -> Optional[np.ndarray]:
        with self._raw_lock:
            return None if self._ultimo_raw is None else self._ultimo_raw.copy()

    def _processar_ia(self, frame: np.ndarray) -> dict:
        try:
            config = {
                'detectar_pessoa'      : self.detectar_pessoa,
                'detectar_veiculo'     : self.detectar_veiculo,
                'detectar_animal'      : self.detectar_animal,
                'reconhecimento_facial': self.reconhecimento_facial,
                'confianca_minima'     : self.confianca_minima,
            }
            return ia_deteccao.processar_frame_completo(frame, config)
        except Exception as e:
            logger.error(f"[Cam {self.cam_id}] Erro no pipeline de IA: {e}")
            return {'objetos': [], 'pessoas_identificadas': [],
                    'tem_pessoa': False, 'tem_veiculo': False,
                    'tem_animal': False}

    def _escalar_resultado(self, resultado: dict,
                           orig_w: int, orig_h: int) -> dict:
        if not resultado:
            return resultado
        sx = FRAME_WIDTH  / orig_w if orig_w else 1
        sy = FRAME_HEIGHT / orig_h if orig_h else 1

        def _esc(b):
            x1, y1, x2, y2 = b
            return (int(x1 * sx), int(y1 * sy), int(x2 * sx), int(y2 * sy))

        return {
            'objetos': [{**o, 'bbox': _esc(o['bbox'])}
                        for o in resultado.get('objetos', [])],
            'pessoas_identificadas': [
                {**p, 'bbox': _esc(p['bbox'])}
                for p in resultado.get('pessoas_identificadas', [])],
            'tem_pessoa' : resultado.get('tem_pessoa', False),
            'tem_veiculo': resultado.get('tem_veiculo', False),
            'tem_animal' : resultado.get('tem_animal', False),
        }

    # ═══════════════════════════════════════════════════════════════════
    #  Decisão de gravação
    # ═══════════════════════════════════════════════════════════════════
    def _avaliar_gravacao(self, movimento: bool,
                          resultado_ia: Optional[dict]) -> bool:
        """
        Decide se o frame atual inicia/mantém uma gravação.
        • IA desligada → qualquer movimento.
        • 'pessoa_especifica' → só ao reconhecer a pessoa-alvo.
        • 'movimento' + categorias marcadas → a IA precisa confirmar.
        Pessoa/animal mantêm a gravação mesmo parados; veículo exige
        movimento (carro estacionado não grava para sempre).
        """
        if not self.ia_ativa:
            return movimento

        modo = self.modo_gravacao
        ia   = resultado_ia or {}

        if modo == 'pessoa_especifica':
            if resultado_ia is None:
                return False
            if not self.pessoa_alvo_id:
                return ia.get('tem_pessoa', False)
            return any(p.get('pessoa_id') == self.pessoa_alvo_id
                       for p in ia.get('pessoas_identificadas', []))

        if modo == 'pessoa':
            return ia.get('tem_pessoa', False)
        if modo == 'veiculo':
            return ia.get('tem_veiculo', False) and movimento
        if modo == 'animal':
            return ia.get('tem_animal', False)

        if not (self.detectar_pessoa or self.detectar_veiculo or
                self.detectar_animal):
            return movimento
        if resultado_ia is None:
            return False

        return ((self.detectar_pessoa  and ia.get('tem_pessoa', False)) or
                (self.detectar_veiculo and ia.get('tem_veiculo', False)
                 and movimento) or
                (self.detectar_animal  and ia.get('tem_animal', False)))

    def _processar_rostos_detectados(self, pessoas_identificadas: list):
        agora = time.time()
        for p in pessoas_identificadas:
            chave = p.get('nome', 'Desconhecido')
            if not p.get('pessoa_id'):
                x1, y1, x2, y2 = p['bbox']
                chave = f"desc_{int((x1+x2)/2//120)}_{int((y1+y2)/2//90)}"
            if len(self._rostos_cooldown) > 200:
                limite = agora - 300
                self._rostos_cooldown = {k: v for k, v in
                    self._rostos_cooldown.items() if v > limite}
            if agora - self._rostos_cooldown.get(chave, 0) < \
               COOLDOWN_SALVAR_ROSTO:
                continue
            self._rostos_cooldown[chave] = agora

            if ia_deteccao.salvar_rosto_detectado(
                    self.db_path, self.rostos_path, self.cam_id, None, p):
                logger.info(f"[Cam {self.cam_id}] 👤 Rosto salvo na "
                            f"galeria: {chave}")
            if 'foto_rosto' in p:
                del p['foto_rosto']

    # ═══════════════════════════════════════════════════════════════════
    #  Conexão
    # ═══════════════════════════════════════════════════════════════════
    def _abrir_captura(self) -> cv2.VideoCapture:
        try:   # OpenCV ≥ 4.5.2: timeouts de abertura/leitura
            return cv2.VideoCapture(
                self.url, cv2.CAP_FFMPEG,
                [cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, OPEN_TIMEOUT_MS,
                 cv2.CAP_PROP_READ_TIMEOUT_MSEC, READ_TIMEOUT_MS])
        except Exception:
            return cv2.VideoCapture(self.url, cv2.CAP_FFMPEG)

    def _tentar_conectar_com(self, protocolo: str) -> Optional[cv2.VideoCapture]:
        cap = None
        try:
            if protocolo == 'tcp':
                opcoes = ('rtsp_transport;tcp|buffer_size;4096000'
                          '|max_delay;500000|reorder_queue_size;0'
                          '|flags;low_delay')
            else:
                opcoes = ('rtsp_transport;udp|buffer_size;4096000'
                          '|max_delay;1000000|reorder_queue_size;500')

            os.environ['OPENCV_FFMPEG_CAPTURE_OPTIONS'] = opcoes
            cap = self._abrir_captura()
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 3)

            if not cap.isOpened():
                cap.release()
                return None

            leu_frame = False
            tentativas = 8 if self._monitor is not None else 5
            for _ in range(tentativas):
                ret, frame = cap.read()
                if ret and frame is not None and frame.size > 0:
                    leu_frame = True
                    del frame
                    break
                time.sleep(0.3 if self._monitor is not None else 0.5)

            if not leu_frame:
                cap.release()
                return None

            logger.info(f"[Cam {self.cam_id}] ✓ Conectado via "
                        f"{protocolo.upper()}.")
            return cap
        except Exception as e:
            logger.warning(f"[Cam {self.cam_id}] Erro {protocolo.upper()}: {e}")
            try:
                if cap:
                    cap.release()
            except Exception:
                pass
            return None

    def _conectar(self) -> Optional[cv2.VideoCapture]:
        modo = (self.transporte or 'auto').lower().strip()
        if modo in ('tcp', 'udp'):
            cap = self._tentar_conectar_com(modo)
            if cap is None:
                self._falhas += 1
            return cap

        cap = self._tentar_conectar_com('tcp')
        if cap is not None:
            return cap
        logger.info(f"[Cam {self.cam_id}] TCP falhou, tentando UDP...")
        cap = self._tentar_conectar_com('udp')
        if cap is not None:
            return cap
        self._falhas += 1
        return None

    def _aguardar_reconexao(self):
        if self._monitor is not None:
            est = self._monitor.estado
            if est == 'dormindo':
                return        # o topo do loop espera o despertar
            if est == 'acordando':
                self._wake_evt.wait(SOLAR_RETRY_S)     # retry rápido
            elif est == 'acordada':
                self._wake_evt.wait(SOLAR_RETRY_S * 3)  # oscilação de rede
            else:
                self._wake_evt.wait(10)                 # offline de verdade
            self._wake_evt.clear()
            return
        espera = RECONECT_WAIT * 6 if self._falhas >= MAX_FALHAS \
                 else RECONECT_WAIT
        logger.info(f"[Cam {self.cam_id}] Reconectando em {espera}s...")
        time.sleep(espera)

    # ── Zona visual ───────────────────────────────────────────────────────
    def _desenhar_zona(self, frame: np.ndarray) -> np.ndarray:
        if len(self._zona_pontos) < 2:
            return frame
        try:
            pts = np.array(self._zona_pontos, dtype=np.int32)
            if len(self._zona_pontos) >= 3:
                overlay = frame.copy()
                cv2.fillPoly(overlay, [pts], (0, 170, 255))
                cv2.addWeighted(overlay, 0.15, frame, 0.85, 0, frame)
                del overlay
            cv2.polylines(frame, [pts], isClosed=True, color=(0, 170, 255),
                          thickness=2, lineType=cv2.LINE_AA)
            for pt in self._zona_pontos:
                cv2.circle(frame, tuple(pt), 4, (0, 200, 255), -1)
        except Exception:
            pass
        return frame

    # ── Detecção de Movimento (MOG2) ──────────────────────────────────────
    def _detectar_movimento(self, frame: np.ndarray) -> bool:
        try:
            if self._mog2 is None:
                self._criar_mog2()

            gray       = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            luma_media = float(np.mean(gray))
            self._modo_noturno = (luma_media < NIGHT_LUMA_THRESHOLD)

            gray_blur = cv2.GaussianBlur(gray, (5, 5), 0)
            fg_mask   = self._mog2.apply(gray_blur)

            self._mog2_warmup += 1
            if self._mog2_warmup <= MOTION_WARMUP:
                return False

            if self._zona_mascara is not None:
                fg_mask = cv2.bitwise_and(fg_mask, fg_mask,
                                          mask=self._zona_mascara)

            kernel  = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
            fg_mask = cv2.morphologyEx(fg_mask, cv2.MORPH_OPEN,  kernel)
            fg_mask = cv2.morphologyEx(fg_mask, cv2.MORPH_CLOSE, kernel)
            fg_mask = cv2.dilate(fg_mask, kernel, iterations=2)

            area_max, area_min = 3000.0, 150.0
            ratio    = (self.sensibilidade - 10) / 90.0
            min_area = int(area_max - ratio * (area_max - area_min))
            min_area = max(int(area_min), min(int(area_max), min_area))

            contours, _ = cv2.findContours(
                fg_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

            movimento_detectado, maior_area = False, 0
            for c in contours:
                area = cv2.contourArea(c)
                if area > min_area:
                    movimento_detectado = True
                    maior_area = max(maior_area, area)

            if movimento_detectado and \
               (self._frame_count - self._last_log_frame) >= 150:
                modo = "🌙noturno" if self._modo_noturno else "☀️diurno"
                logger.info(f"[Cam {self.cam_id}] [{modo}] mov=SIM ► "
                            f"min_area={min_area} maior_area={maior_area:.0f} "
                            f"luma={luma_media:.1f}")
                self._last_log_frame = self._frame_count
            return movimento_detectado

        except Exception as e:
            logger.error(f"[Cam {self.cam_id}] Erro na detecção: {e}",
                         exc_info=True)
            return False

    # ═══════════════════════════════════════════════════════════════════
    #  Gravação
    # ═══════════════════════════════════════════════════════════════════
    def _gerenciar_gravacao(self, frame: np.ndarray, deve_gravar: bool,
                            resultado_ia: Optional[dict] = None):
        agora = time.time()

        if deve_gravar:
            self._ultimo_ativo = agora
            if not self._recording:
                pre = [f for (t, f) in self._frames_buffer
                       if agora - t <= PRE_ROLL_S]
                self._iniciar_gravacao(preload=pre)
                self._frames_buffer.clear()

        if self._recording:
            if not deve_gravar:
                self._verificar_fim(agora)

            # Segmenta arquivos muito longos SEM perder nenhum frame
            if self._recording and agora - self._seg_inicio > MAX_SEGMENTO_S:
                logger.info(f"[Cam {self.cam_id}] Segmento de "
                            f"{MAX_SEGMENTO_S//60} min — continuando em novo "
                            f"arquivo sem corte.")
                self._finalizar_gravacao()
                self._iniciar_gravacao(preload=[])
                self._ultimo_ativo = agora

            if self._recording:
                if resultado_ia:
                    for obj in resultado_ia.get('objetos', []):
                        self._evento_objetos.add(obj['tipo'])
                    for p in resultado_ia.get('pessoas_identificadas', []):
                        self._evento_pessoas.add(p.get('nome', 'Desconhecido'))
                if self._video_writer is not None:
                    self._video_writer.write(frame)
                    self._evento_frames += 1
                return

        self._frames_buffer.append((agora, frame))

    def _verificar_fim(self, agora: float):
        """
        Decide se já pode encerrar. Com IA ligada só encerra quando, além
        do tempo de sobra, a IA confirmou a SAÍDA em vários resultados
        seguidos. Se a IA estiver lenta/travada, o teto é POS_EVENTO_MAX_S.
        """
        ocioso = agora - self._ultimo_ativo
        if self._filtro_ia_ativo():
            if ocioso < POS_EVENTO_S:
                return
            if (self._ia_neg_seq < SAIDA_IA_CONFIRMACOES and
                    ocioso < POS_EVENTO_MAX_S):
                return
        elif ocioso < POS_EVENTO_SEM_IA_S:
            return
        self._finalizar_gravacao()

    def _iniciar_gravacao(self, preload=None, audio_ja: bool = False,
                          inicio_dt: Optional[datetime] = None):
        """Abre o arquivo Câmera/Data e escreve o pré-roll."""
        try:
            agora    = inicio_dt or datetime.now()
            ts       = agora.strftime("%Y%m%d_%H%M%S")
            modo_tag = "noite" if self._modo_noturno else "dia"
            filename = f"cam{self.cam_id}_{ts}_{modo_tag}.mp4"
            data_str = agora.strftime("%Y-%m-%d")

            dir_evento = os.path.join(self.gravacoes_path,
                                      self._pasta_camera, data_str)
            os.makedirs(dir_evento, exist_ok=True)
            filepath = os.path.join(dir_evento, filename)
            if os.path.exists(filepath):   # segmento no mesmo segundo
                filepath = filepath[:-4] + f"_{int(time.time()*1000)%1000}.mp4"
                filename = os.path.basename(filepath)

            fps = int(round(min(30.0, max(5.0, self._fps_real))))
            fourcc = cv2.VideoWriter_fourcc(*'mp4v')
            self._video_writer = cv2.VideoWriter(
                filepath, fourcc, fps, (FRAME_WIDTH, FRAME_HEIGHT))

            if not self._video_writer.isOpened():
                logger.error(f"[Cam {self.cam_id}] Falha ao criar VideoWriter!")
                self._video_writer = None
                return

            n = 0
            for f in (preload or []):
                self._video_writer.write(f)
                n += 1

            self._recording            = True
            self._evento_path          = filepath
            self._evento_rel_dir       = self._juntar_rel(
                self._pasta_camera, data_str)
            self._evento_frames        = n
            self._evento_fps           = fps
            self._evento_objetos       = set()
            self._evento_pessoas       = set()
            self._evento_inicio_dt     = agora
            self._seg_inicio           = time.time()

            if audio_ja:
                self._audio_offset = 0.0
            else:
                self._audio_offset = n / float(fps)
                self._iniciar_captura_audio()

            logger.info(
                f"[Cam {self.cam_id}] ► GRAVAÇÃO INICIADA "
                f"[{'🌙 noturno' if self._modo_noturno else '☀️ diurno'}]"
                f"[{'com zona' if self._zona_mascara is not None else 'sem zona'}]"
                f"[{('IA:' + self.modo_gravacao) if self.ia_ativa else 'sem IA'}]"
                f"[{'c/ áudio' if self._audio_process else 'sem áudio'}]"
                f"[{fps}fps · pré-roll {n}f]: "
                f"{self._evento_rel_dir}/{filename}")
        except Exception as e:
            logger.error(f"[Cam {self.cam_id}] Erro ao iniciar gravação: {e}",
                         exc_info=True)
            self._recording = False

    # ── Áudio paralelo ─────────────────────────────────────────────────────
    def _iniciar_captura_audio(self):
        """FFmpeg paralelo (2ª conexão) só para o áudio, em arquivo temp."""
        self._audio_process, self._audio_temp_path = None, ''
        if not _FFMPEG_OK:
            return
        try:
            audio_path = os.path.join(
                tempfile.gettempdir(),
                f"rrfs_audio_cam{self.cam_id}_{int(time.time()*1000)}.aac")
            rtsp_transport = 'udp' if (self.transporte or '').lower() == 'udp' \
                             else 'tcp'
            cmd = [_FFMPEG_PATH, '-y', '-rtsp_transport', rtsp_transport,
                   '-i', self.url, '-vn', '-acodec', 'aac',
                   '-ar', '44100', '-ac', '1', '-loglevel', 'error',
                   audio_path]
            self._audio_process = subprocess.Popen(
                cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL)
            self._audio_temp_path = audio_path
        except Exception as e:
            logger.warning(f"[Cam {self.cam_id}] Sem captura de áudio: {e}")
            self._audio_process, self._audio_temp_path = None, ''

    @staticmethod
    def _parar_audio_async(proc: Optional[subprocess.Popen]):
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass

    @staticmethod
    def _aguardar_audio(proc: Optional[subprocess.Popen]):
        if proc is None:
            return
        try:
            proc.terminate()
            try:
                proc.wait(timeout=AUDIO_STOP_TIMEOUT)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
        except Exception:
            pass

    @staticmethod
    def _remover_arquivo(caminho: str):
        if caminho and os.path.exists(caminho):
            try:
                os.remove(caminho)
            except Exception:
                pass

    # ── Conversão H.264 (+ áudio) ───────────────────────────────────────────
    def _converter_h264_ffmpeg(self, filepath: str, audio_path: str,
                               audio_offset: float, duracao_s: float) -> bool:
        if not _FFMPEG_OK:
            return False

        tmp = filepath + '.tmp.mp4'
        tem_audio = bool(audio_path) and os.path.exists(audio_path) and \
            os.path.getsize(audio_path) > AUDIO_TAMANHO_MINIMO_BYTES
        timeout = max(120, int(duracao_s * 1.5) + 60)

        def _rodar(com_audio: bool) -> bool:
            cmd = [_FFMPEG_PATH, '-y', '-i', filepath]
            if com_audio:
                cmd += ['-itsoffset', f'{audio_offset:.2f}', '-i', audio_path]
            cmd += ['-c:v', 'libx264', '-preset', 'ultrafast', '-crf', '23',
                    '-pix_fmt', 'yuv420p', '-threads', '2',
                    '-movflags', '+faststart']
            cmd += (['-c:a', 'aac', '-b:a', '128k', '-shortest']
                    if com_audio else ['-an'])
            cmd += ['-loglevel', 'error', tmp]
            r = subprocess.run(cmd, stdout=subprocess.DEVNULL,
                               stderr=subprocess.PIPE, timeout=timeout)
            if r.returncode != 0:
                logger.error(f"[Cam {self.cam_id}] FFmpeg erro: "
                             f"{r.stderr.decode(errors='ignore')[-300:]}")
                self._remover_arquivo(tmp)
                return False
            if not os.path.exists(tmp) or os.path.getsize(tmp) < 10 * 1024:
                self._remover_arquivo(tmp)
                return False
            os.replace(tmp, filepath)
            return True

        try:
            logger.info(f"[Cam {self.cam_id}] Convertendo → H.264"
                        f"{' + áudio' if tem_audio else ''}...")
            ok = _rodar(tem_audio)
            if not ok and tem_audio:
                logger.warning(f"[Cam {self.cam_id}] Refazendo sem áudio...")
                ok = _rodar(False)
                tem_audio = False
            if ok:
                logger.info(f"[Cam {self.cam_id}] ✓ H.264"
                            f"{' c/ áudio' if tem_audio else ''}: "
                            f"{os.path.getsize(filepath)/1024/1024:.1f} MB")
            return ok
        except subprocess.TimeoutExpired:
            logger.error(f"[Cam {self.cam_id}] Timeout FFmpeg.")
            self._remover_arquivo(tmp)
            return False
        except Exception as e:
            logger.error(f"[Cam {self.cam_id}] Erro FFmpeg: {e}")
            self._remover_arquivo(tmp)
            return False

    # ── Finalização (em thread separada: a captura NUNCA para) ──────────────
    def _finalizar_gravacao(self, bloqueante: bool = False):
        if not self._recording:
            return
        try:
            if self._video_writer:
                self._video_writer.release()
                self._video_writer = None
        except Exception:
            pass

        agora = datetime.now()
        ficha = {
            'filepath'    : self._evento_path,
            'rel_dir'     : self._evento_rel_dir,
            'frames'      : self._evento_frames,
            'fps'         : self._evento_fps,
            'objetos'     : set(self._evento_objetos),
            'pessoas'     : set(self._evento_pessoas),
            'inicio_dt'   : self._evento_inicio_dt,
            'duracao_s'   : (agora - self._evento_inicio_dt).total_seconds()
                            if self._evento_inicio_dt else 1,
            'audio_proc'  : self._audio_process,
            'audio_path'  : self._audio_temp_path,
            'audio_offset': self._audio_offset,
        }
        # estado pronto para um novo evento IMEDIATAMENTE
        self._parar_audio_async(self._audio_process)
        self._audio_process, self._audio_temp_path = None, ''
        self._recording      = False
        self._evento_path    = ''
        self._evento_rel_dir = ''
        self._evento_frames  = 0
        self._evento_objetos = set()
        self._evento_pessoas = set()
        self._evento_inicio_dt = None

        if bloqueante:
            self._processar_finalizacao(ficha)
            return
        self._finalizadores = [t for t in self._finalizadores if t.is_alive()]
        t = threading.Thread(target=self._processar_finalizacao,
                             args=(ficha,), daemon=True,
                             name=f"fin-{self.cam_id}")
        t.start()
        self._finalizadores.append(t)

    def _processar_finalizacao(self, f: dict):
        audio_path = f['audio_path']
        try:
            self._aguardar_audio(f['audio_proc'])
            filepath = f['filepath']
            if not filepath or not os.path.exists(filepath):
                logger.warning(f"[Cam {self.cam_id}] Arquivo não encontrado: "
                               f"{filepath}")
                return
            tamanho = os.path.getsize(filepath)
            if tamanho < 50 * 1024:
                os.remove(filepath)
                logger.warning(f"[Cam {self.cam_id}] Vídeo descartado "
                               f"({tamanho} bytes - muito pequeno).")
                return

            with _SEM_CONVERSAO:
                self._converter_h264_ffmpeg(filepath, audio_path,
                                            f['audio_offset'], f['duracao_s'])
            if os.path.exists(filepath):
                tamanho = os.path.getsize(filepath)

            thumb_name = os.path.basename(filepath).replace('.mp4', '.jpg')
            thumb_dir = os.path.join(self.thumbs_path, f['rel_dir']) \
                        if f['rel_dir'] else self.thumbs_path
            os.makedirs(thumb_dir, exist_ok=True)
            idx = int((f['audio_offset'] + 1.0) * f['fps'])
            self._gerar_thumbnail(filepath, os.path.join(thumb_dir, thumb_name),
                                  idx)

            duracao = max(1, int(f['duracao_s']))
            objetos_json = json.dumps(sorted(f['objetos'])) \
                           if f['objetos'] else ''
            pessoas_str  = ', '.join(sorted(f['pessoas'])) \
                           if f['pessoas'] else ''

            if f['rel_dir']:
                video_rel = self._juntar_rel(f['rel_dir'],
                                             os.path.basename(filepath))
                thumb_rel = self._juntar_rel(f['rel_dir'], thumb_name)
            else:
                video_rel, thumb_rel = os.path.basename(filepath), thumb_name

            with get_conexao(self.db_path) as conn:
                cur = conn.execute(
                    """INSERT INTO eventos
                       (camera_id, arquivo_video, arquivo_thumb,
                        duracao, tamanho_bytes,
                        objetos_detectados, pessoa_reconhecida)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (self.cam_id, video_rel, thumb_rel, duracao, tamanho,
                     objetos_json, pessoas_str))
                evento_id = cur.lastrowid
                if f['inicio_dt']:
                    conn.execute(
                        "UPDATE rostos_detectados SET evento_id=? "
                        "WHERE camera_id=? AND evento_id IS NULL "
                        "AND data_deteccao >= ?",
                        (evento_id, self.cam_id,
                         f['inicio_dt'].strftime('%Y-%m-%d %H:%M:%S')))

            logger.info(f"[Cam {self.cam_id}] ■ SALVO: {video_rel} · "
                        f"{duracao}s · {tamanho/1024/1024:.1f} MB"
                        f"{' · ' + pessoas_str if pessoas_str else ''}")
        except Exception as e:
            logger.error(f"[Cam {self.cam_id}] Erro ao finalizar: {e}",
                         exc_info=True)
        finally:
            self._remover_arquivo(audio_path)

    def _gerar_thumbnail(self, video_path: str, thumb_path: str,
                         idx: int = 0):
        """Miniatura de um instante com o alvo em cena (não do pré-roll)."""
        try:
            cap = cv2.VideoCapture(video_path)
            total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
            if total > 1 and idx > 0:
                cap.set(cv2.CAP_PROP_POS_FRAMES, min(idx, total - 1))
            ret, frame = cap.read()
            if not ret:
                cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                ret, frame = cap.read()
            if ret:
                cv2.imwrite(thumb_path, frame, [cv2.IMWRITE_JPEG_QUALITY, 85])
            cap.release()
        except Exception as e:
            logger.error(f"[Cam {self.cam_id}] Erro thumbnail: {e}")

    # ═══════════════════════════════════════════════════════════════════
    #  Interface pública
    # ═══════════════════════════════════════════════════════════════════
    def get_frame(self) -> Optional[bytes]:
        """JPEG atual. Câmera solar sem vídeo mostra DORMINDO/ACORDANDO."""
        if self._monitor is not None and not self.online:
            est = self.estado_energia()
            jpg = self._cache_off.get(est)
            if jpg is None:
                jpg = self._montar_frame_estado(est)
                self._cache_off[est] = jpg
            # ping muda: refaz a cada ~3 s para o número de latência andar
            if time.time() - getattr(self, '_cache_off_t', 0) > 3:
                self._cache_off_t = time.time()
                self._cache_off.pop(est, None)
            return jpg
        with self._lock:
            return self._frame_jpeg

    def get_frame_vivo(self) -> Optional[bytes]:
        with self._lock:
            return self._frame_jpeg

    def atualizar_config(self, gravar: bool, sensibilidade: int):
        mudou_sensib   = (sensibilidade != self.sensibilidade)
        self.gravar        = gravar
        self.sensibilidade = sensibilidade
        if mudou_sensib:
            self._resetar_mog2()
        if not gravar:
            self._descartar_provisorio("gravação desativada")
            if self._recording:
                self._finalizar_gravacao()

    def atualizar_config_ia(self, ia_ativa: bool, detectar_pessoa: bool,
                            detectar_veiculo: bool, detectar_animal: bool,
                            reconhecimento_facial: bool,
                            confianca_minima: float, modo_gravacao: str,
                            pessoa_alvo_id: Optional[int]):
        self.ia_ativa              = ia_ativa
        self.detectar_pessoa       = detectar_pessoa
        self.detectar_veiculo      = detectar_veiculo
        self.detectar_animal       = detectar_animal
        self.reconhecimento_facial = reconhecimento_facial
        self.confianca_minima      = confianca_minima
        self.modo_gravacao         = modo_gravacao
        self.pessoa_alvo_id        = pessoa_alvo_id
        self._ia_ultima_execucao   = 0.0
        self._ia_ultimo_resultado  = None
        self._ia_neg_seq           = 0
        for h in self._ia_hist.values():
            h.clear()

    def encerrar(self):
        logger.info(f"[Cam {self.cam_id}] Encerrando '{self.nome}'...")
        self.ativo  = False
        self.online = False
        self._wake_evt.set()
        self._ia_evento.set()
        if self._monitor is not None:
            self._monitor.parar()
        self._descartar_provisorio("encerrando")
        self._finalizar_gravacao(bloqueante=True)
        self._parar_audio_async(self._audio_process)
        self._remover_arquivo(self._audio_temp_path)
        with self._lock:
            self._frame_jpeg = None
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=8)
        if self._ia_thread and self._ia_thread.is_alive():
            self._ia_thread.join(timeout=5)
        for t in list(self._finalizadores):
            t.join(timeout=60)
        with self._raw_lock:
            self._ultimo_raw = None
        self._frames_buffer.clear()
        self._rostos_cooldown.clear()
        self._ia_ultimo_resultado = None
        if self._zona_mascara is not None:
            del self._zona_mascara
            self._zona_mascara = None
        self._mog2 = None
        gc.collect()
        logger.info(f"[Cam {self.cam_id}] ✓ Encerrado.")


# ═══════════════════════════════════════════════════════════════════════════
#  Gerenciador Global
# ═══════════════════════════════════════════════════════════════════════════
_streams      : Dict[int, StreamCamera] = {}
_streams_lock : threading.Lock          = threading.Lock()


def adicionar_stream(cam_id: int, nome: str, url: str,
                     gravar: bool = False, sensibilidade: int = 50,
                     gravacoes_path: str = '', thumbs_path: str = '',
                     rostos_path: str = '',
                     zona_pontos: str = '', transporte: str = 'auto',
                     ia_ativa: bool = False,
                     detectar_pessoa: bool = True,
                     detectar_veiculo: bool = False,
                     detectar_animal: bool = False,
                     reconhecimento_facial: bool = False,
                     confianca_minima: float = 0.5,
                     modo_gravacao: str = 'movimento',
                     pessoa_alvo_id: Optional[int] = None,
                     ip: str = '', camera_solar: bool = False,
                     porta: int = 0):
    with _streams_lock:
        if cam_id in _streams:
            _streams[cam_id].encerrar()
        _streams[cam_id] = StreamCamera(
            cam_id, nome, url, gravar, sensibilidade,
            gravacoes_path, thumbs_path, rostos_path,
            zona_pontos, transporte,
            ia_ativa, detectar_pessoa, detectar_veiculo,
            detectar_animal, reconhecimento_facial,
            confianca_minima, modo_gravacao, pessoa_alvo_id,
            ip, camera_solar, porta
        )


def remover_stream(cam_id: int):
    with _streams_lock:
        if cam_id in _streams:
            _streams[cam_id].encerrar()
            del _streams[cam_id]
            gc.collect()


def atualizar_config_stream(cam_id: int, gravar: bool, sensibilidade: int):
    with _streams_lock:
        if cam_id in _streams:
            _streams[cam_id].atualizar_config(gravar, sensibilidade)


def atualizar_zona_stream(cam_id: int, zona_pontos: str):
    with _streams_lock:
        if cam_id in _streams:
            _streams[cam_id].atualizar_zona(zona_pontos)


def atualizar_config_ia_stream(cam_id: int, **kwargs):
    with _streams_lock:
        if cam_id in _streams:
            _streams[cam_id].atualizar_config_ia(**kwargs)


def atualizar_solar_stream(cam_id: int, solar: bool, ip: str):
    """Liga/desliga o modo câmera solar em tempo real."""
    with _streams_lock:
        if cam_id in _streams:
            _streams[cam_id].atualizar_solar(solar, ip)


def notificar_ptz_estado(cam_id: int, em_movimento: bool):
    with _streams_lock:
        if cam_id in _streams:
            _streams[cam_id].marcar_ptz_movimento(em_movimento)


def obter_frame_cv2(cam_id: int) -> Optional[np.ndarray]:
    """Último frame (JPEG→numpy) para a auto-calibração PTZ."""
    with _streams_lock:
        stream = _streams.get(cam_id)
        frame_bytes = stream.get_frame_vivo() if stream else None
    if not frame_bytes:
        return None
    try:
        arr = np.frombuffer(frame_bytes, dtype=np.uint8)
        return cv2.imdecode(arr, cv2.IMREAD_COLOR)
    except Exception as e:
        logger.error(f"Erro ao decodificar frame cam {cam_id}: {e}")
        return None


def obter_frame_limpo(cam_id: int) -> Optional[np.ndarray]:
    with _streams_lock:
        stream = _streams.get(cam_id)
    return stream.get_frame_limpo() if stream else None


def status_stream(cam_id: int) -> bool:
    with _streams_lock:
        return _streams[cam_id].online if cam_id in _streams else False


def estado_stream(cam_id: int) -> str:
    """'online' | 'dormindo' | 'acordando' | 'offline'"""
    with _streams_lock:
        return _streams[cam_id].estado_energia() \
               if cam_id in _streams else 'offline'


def listar_streams() -> list:
    with _streams_lock:
        agora = time.time()
        resultado = []
        for cid, s in _streams.items():
            deteccao_recente = (agora - s._ia_ultima_execucao) < 5
            ultimo = s._ia_ultimo_resultado if deteccao_recente else None
            mon = s._monitor.info() if s._monitor else {}
            resultado.append({
                'id'                 : cid,
                'nome'               : s.nome,
                'online'             : s.online,
                'estado'             : s.estado_energia(),
                'solar'              : s.camera_solar,
                'latencia_ms'        : mon.get('latencia'),
                'gravando'           : s._recording,
                'gravando_ram'       : s._prov_ativo,
                'noturno'            : s._modo_noturno,
                'tem_zona'           : s._zona_mascara is not None,
                'falhas'             : s._falhas,
                'transporte'         : s.transporte,
                'ia_ativa'           : s.ia_ativa,
                'ptz_em_movimento'   : s.ptz_em_movimento,
                'objetos_detectados' : [
                    o['tipo'] for o in (ultimo or {}).get('objetos', [])],
                'pessoas_detectadas' : [
                    {'nome': p.get('nome'), 'confianca': p.get('confianca')}
                    for p in (ultimo or {}).get('pessoas_identificadas', [])],
            })
        return resultado


def encerrar_todos_streams():
    with _streams_lock:
        for s in _streams.values():
            s.encerrar()
        _streams.clear()
    gc.collect()
    logger.info("Todos os streams encerrados.")


def iniciar_streams_salvos(db_path: str, gravacoes_path: str,
                           thumbs_path: str, rostos_path: str):
    from urllib.parse import quote

    time.sleep(2)
    logger.info("Iniciando streams salvos...")

    try:
        motor = ia_deteccao.obter_motor_ia()
        motor.recarregar_pessoas(db_path)
    except Exception as e:
        logger.error(f"Erro ao preparar motor de IA: {e}")

    try:
        with get_conexao(db_path) as conn:
            rows = conn.execute(
                """SELECT id, nome, ip, porta, usuario, senha,
                          gravar, sensibilidade, zona_pontos,
                          COALESCE(protocolo, 'rtsp')  as protocolo,
                          COALESCE(rtsp_path,  '')     as rtsp_path,
                          COALESCE(transporte, 'auto') as transporte,
                          COALESCE(camera_solar, 0)    as camera_solar,
                          COALESCE(ia_ativa, 0)               as ia_ativa,
                          COALESCE(detectar_pessoa, 1)        as detectar_pessoa,
                          COALESCE(detectar_veiculo, 0)       as detectar_veiculo,
                          COALESCE(detectar_animal, 0)        as detectar_animal,
                          COALESCE(reconhecimento_facial, 0)  as reconhecimento_facial,
                          COALESCE(confianca_minima, 0.5)     as confianca_minima,
                          COALESCE(modo_gravacao, 'movimento') as modo_gravacao,
                          pessoa_alvo_id
                   FROM cameras WHERE ativa = 1"""
            ).fetchall()

        for row in rows:
            rtsp_path   = row['rtsp_path']  or ''
            transporte  = row['transporte'] or 'auto'
            usuario_raw = row['usuario']    or ''
            senha_raw   = row['senha']      or ''

            usuario_enc = quote(usuario_raw, safe='%') if usuario_raw else ''
            senha_enc   = quote(senha_raw,   safe='%') if senha_raw   else ''
            if usuario_enc and senha_enc:
                auth = f"{usuario_enc}:{senha_enc}@"
            elif usuario_enc:
                auth = f"{usuario_enc}@"
            else:
                auth = ""

            if is_dvrip(row['protocolo']):
                url = registrar_camera_dvrip(
                    row['id'], row['ip'], row['porta'], usuario_raw, senha_raw)
                transporte = 'tcp'
            elif rtsp_path:
                url = f"rtsp://{auth}{row['ip']}/{rtsp_path.strip().lstrip('/')}"
            else:
                url = f"rtsp://{auth}{row['ip']}:{row['porta']}/live/ch00_0"

            adicionar_stream(
                row['id'], row['nome'], url,
                bool(row['gravar']), row['sensibilidade'],
                gravacoes_path, thumbs_path, rostos_path,
                row['zona_pontos'] or '', transporte,
                bool(row['ia_ativa']), bool(row['detectar_pessoa']),
                bool(row['detectar_veiculo']), bool(row['detectar_animal']),
                bool(row['reconhecimento_facial']),
                float(row['confianca_minima']), row['modo_gravacao'],
                row['pessoa_alvo_id'],
                row['ip'], bool(row['camera_solar']), int(row['porta'] or 0)
            )
            time.sleep(0.5)

        logger.info(f"{len(rows)} câmera(s) iniciada(s).")
    except Exception as e:
        logger.error(f"Erro ao iniciar streams: {e}", exc_info=True)


# ── Frame offline genérico ────────────────────────────────────────────────
_frame_offline: Optional[bytes] = None


def get_frame_offline() -> bytes:
    global _frame_offline
    if _frame_offline is None:
        img = np.zeros((FRAME_HEIGHT, FRAME_WIDTH, 3), dtype=np.uint8)
        cv2.putText(img, 'CAMERA OFFLINE', (100, 170),
                    cv2.FONT_HERSHEY_SIMPLEX, 1.2, (0, 0, 180), 2,
                    cv2.LINE_AA)
        cv2.putText(img, 'Aguardando conexao...', (120, 210),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.7, (100, 100, 100), 1,
                    cv2.LINE_AA)
        _, buf = cv2.imencode('.jpg', img, [cv2.IMWRITE_JPEG_QUALITY, 60])
        _frame_offline = buf.tobytes()
    return _frame_offline


def gerar_mjpeg(cam_id: int):
    """Só reenvia quando o frame muda (ou 1×/s como keep-alive)."""
    ultimo, t_envio = None, 0.0
    while True:
        with _streams_lock:
            stream = _streams.get(cam_id)
        frame = (stream.get_frame() if stream else None) or get_frame_offline()
        agora = time.time()
        if frame is not ultimo or (agora - t_envio) >= 1.0:
            ultimo, t_envio = frame, agora
            yield (b'--frame\r\nContent-Type: image/jpeg\r\n\r\n'
                   + frame + b'\r\n')
        time.sleep(0.04)


@streaming_bp.route('/stream/<int:cam_id>')
@login_required
def video_feed(cam_id: int):
    return Response(
        gerar_mjpeg(cam_id),
        mimetype='multipart/x-mixed-replace; boundary=frame',
        headers={'Cache-Control': 'no-cache, no-store, must-revalidate',
                 'Pragma': 'no-cache', 'Expires': '0'}
    )
