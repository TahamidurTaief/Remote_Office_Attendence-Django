/* State and voice input for <c-ai-chatbot>. */
document.addEventListener('alpine:init', () => {
  Alpine.data('ftChatbot', () => ({
    open: false,
    minimized: false,
    hovering: false,
    message: '',
    loading: false,
    selectedLang: localStorage.getItem('ft_ai_voice_lang') || 'bn-BD',
    isRecording: false,
    volumeLevel: 0,
    interimText: '',
    recognition: null,
    audioContext: null,
    analyser: null,
    mediaStream: null,
    animFrameId: null,
    waveBars: [4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 4],
    panelReady: null,
    posX: null,
    posY: null,
    isDragging: false,
    dragMoved: false,
    dragStartX: 0,
    dragStartY: 0,
    origX: 0,
    origY: 0,
    clampX(x) {
      const btnW = 48, pad = 12;
      const winW = window.innerWidth || 1024;
      return Math.max(pad, Math.min(x, winW - btnW - pad));
    },
    clampY(y) {
      const btnH = 48, pad = 12;
      const winW = window.innerWidth || 1024;
      const winH = window.innerHeight || 768;
      const bottomReserve = winW < 768 ? 72 : pad;
      return Math.max(pad, Math.min(y, winH - btnH - bottomReserve));
    },
    initPosition() {
      const saved = localStorage.getItem('ft_ai_btn_pos');
      if (saved) {
        try {
          const p = JSON.parse(saved);
          if (typeof p.x === 'number' && typeof p.y === 'number') {
            this.posX = this.clampX(p.x);
            this.posY = this.clampY(p.y);
            return;
          }
        } catch(e) {}
      }
      const winW = window.innerWidth || 1024;
      const winH = window.innerHeight || 768;
      this.posX = Math.max(12, winW - 64);
      this.posY = winW < 768 ? Math.max(12, winH - 120) : Math.max(12, winH - 64);
    },
    resetPosition() {
      try { localStorage.removeItem('ft_ai_btn_pos'); } catch(e) {}
      const winW = window.innerWidth || 1024;
      const winH = window.innerHeight || 768;
      this.posX = Math.max(12, winW - 64);
      this.posY = winW < 768 ? Math.max(12, winH - 120) : Math.max(12, winH - 64);
    },
    onPointerDown(e) {
      if (e.button !== 0 && e.pointerType === 'mouse') return;
      this.isDragging = true;
      this.dragMoved = false;
      this.dragStartX = e.clientX;
      this.dragStartY = e.clientY;
      this.origX = (this.posX !== null) ? this.posX : Math.max(12, (window.innerWidth || 1024) - 64);
      this.origY = (this.posY !== null) ? this.posY : Math.max(12, (window.innerHeight || 768) - 64);
      try { e.currentTarget.setPointerCapture(e.pointerId); } catch(err) {}
    },
    onPointerMove(e) {
      if (!this.isDragging) return;
      const dx = e.clientX - this.dragStartX;
      const dy = e.clientY - this.dragStartY;
      if (!this.dragMoved && (Math.abs(dx) > 2 || Math.abs(dy) > 2)) {
        this.dragMoved = true;
        this.hovering = false;
      }
      if (this.dragMoved) {
        requestAnimationFrame(() => {
          this.posX = this.clampX(this.origX + dx);
          this.posY = this.clampY(this.origY + dy);
        });
      }
    },
    onPointerUp(e) {
      if (!this.isDragging) return;
      this.isDragging = false;
      try { e.currentTarget.releasePointerCapture(e.pointerId); } catch(err) {}
      if (this.dragMoved) {
        try {
          localStorage.setItem('ft_ai_btn_pos', JSON.stringify({ x: this.posX, y: this.posY }));
        } catch(err) {}
      }
    },
    onPointerCancel() {
      this.isDragging = false;
    },
    handleButtonClick(e) {
      if (this.dragMoved) {
        e.preventDefault();
        e.stopPropagation();
        this.dragMoved = false;
        return;
      }
      this.toggle();
    },
    getModalStyle() {
      if (!this.open || this.minimized) return '';
      const btnX = (this.posX !== null) ? this.posX : ((window.innerWidth || 1024) - 64);
      const btnY = (this.posY !== null) ? this.posY : ((window.innerHeight || 768) - 64);
      const btnSize = 48;
      const winW = window.innerWidth || 1024;
      const winH = window.innerHeight || 768;
      const modalW = Math.min(400, winW - 24);
      const modalH = Math.min(520, winH - 24);
      const pad = 12;
  
      let left, top;
      if (btnX > winW / 2) {
        left = btnX - modalW - 12;
        if (left < pad) {
          left = Math.max(pad, btnX + btnSize - modalW);
        }
      } else {
        left = btnX + btnSize + 12;
        if (left + modalW > winW - pad) {
          left = Math.min(winW - modalW - pad, btnX);
        }
      }
  
      if (btnY > winH / 2) {
        top = btnY + btnSize - modalH;
        if (top < pad) top = pad;
      } else {
        top = btnY;
        if (top + modalH > winH - pad) {
          top = Math.max(pad, winH - modalH - pad);
        }
      }
  
      left = Math.max(pad, Math.min(left, winW - modalW - pad));
      top = Math.max(pad, Math.min(top, winH - modalH - pad));
  
      return `left: ${Math.round(left)}px; top: ${Math.round(top)}px; width: ${modalW}px; height: ${modalH}px;`;
    },
    getPillStyle() {
      if (!this.open || !this.minimized) return '';
      const btnX = (this.posX !== null) ? this.posX : ((window.innerWidth || 1024) - 64);
      const btnY = (this.posY !== null) ? this.posY : ((window.innerHeight || 768) - 64);
      const btnSize = 48;
      const winW = window.innerWidth || 1024;
      const winH = window.innerHeight || 768;
      const pillW = 200;
      const pad = 12;
  
      let left = (btnX > winW / 2) ? (btnX - pillW - 10) : (btnX + btnSize + 10);
      left = Math.max(pad, Math.min(left, winW - pillW - pad));
      let top = Math.max(pad, Math.min(btnY + 6, winH - 48 - pad));
  
      return `left: ${Math.round(left)}px; top: ${Math.round(top)}px;`;
    },
    init() {
      this.initPosition();
      window.addEventListener('resize', () => {
        if (this.posX !== null && this.posY !== null) {
          this.posX = this.clampX(this.posX);
          this.posY = this.clampY(this.posY);
        }
      });
      window.addEventListener('open-ai-chatbot', (e) => {
        this.open = true;
        this.minimized = false;
        this.focusInput(e && e.detail && e.detail.message);
      });
      window.addEventListener('close-ai-chatbot', () => {
        this.open = false;
        this.minimized = false;
      });
      if (window.lucide) {
        this.$nextTick(() => { lucide.createIcons(); });
      }
    },
    toggle() {
      if (this.minimized) {
        this.minimized = false;
        this.open = true;
      } else {
        this.open = !this.open;
      }
      if (this.open && !this.minimized) this.focusInput();
    },
    // The window is fetched once, the first time somebody opens it.
    loadPanel() {
      if (!this.panelReady) {
        const slot = this.$refs.panel;
        this.panelReady = fetch(slot.dataset.src, { credentials: 'same-origin', headers: { 'X-Requested-With': 'XMLHttpRequest' } })
          .then((response) => { if (!response.ok || response.redirected) throw new Error('panel'); return response.text(); })
          .then((html) => { slot.innerHTML = html; return new Promise((done) => setTimeout(done, 30)); })
          .then(() => {
            const form = document.getElementById('ai-chat-form');
            if (form && window.htmx) htmx.process(form);
            if (window.lucide) lucide.createIcons();
          })
          .catch(() => {
            this.panelReady = null;
            this.open = false;
            if (window.showToast) window.showToast('The assistant could not be opened. Check the connection.', 'error');
            throw new Error('panel');
          });
      }
      return this.panelReady;
    },
    focusInput(message) {
      this.loadPanel().then(() => {
        const input = document.getElementById('ai-chat-input');
        if (!input) return;
        if (message) { this.message = message; input.value = message; }
        input.focus();
      }).catch(() => {});
    },
    setLanguage(lang) {
      this.selectedLang = lang;
      try { localStorage.setItem('ft_ai_voice_lang', lang); } catch(e) {}
      if (this.isRecording) {
        this.stopVoice();
        setTimeout(() => this.startVoice(), 250);
      }
    },
    toggleVoice() {
      if (this.isRecording) {
        this.stopVoice();
      } else {
        this.startVoice();
      }
    },
    async startVoice() {
      const SpeechRec = window.SpeechRecognition || window.webkitSpeechRecognition;
      if (!SpeechRec) {
        window.showToast('Speech recognition is not supported in this browser. Please use Chrome, Edge, or a modern mobile browser.', 'error');
        return;
      }
  
      try {
        this.mediaStream = await navigator.mediaDevices.getUserMedia({ audio: true });
      } catch(err) {
        console.warn('Mic access error:', err);
        window.showToast('Microphone permission is required for voice input.', 'error');
        return;
      }
  
      try {
        const AudioCtx = window.AudioContext || window.webkitAudioContext;
        this.audioContext = new AudioCtx();
        if (this.audioContext.state === 'suspended') {
          await this.audioContext.resume();
        }
        const source = this.audioContext.createMediaStreamSource(this.mediaStream);
        this.analyser = this.audioContext.createAnalyser();
        this.analyser.fftSize = 64;
        source.connect(this.analyser);
  
        const dataArray = new Uint8Array(this.analyser.frequencyBinCount);
        const updateWave = () => {
          if (!this.isRecording) return;
          this.analyser.getByteFrequencyData(dataArray);
          let sum = 0;
          for (let i = 0; i < dataArray.length; i++) {
            sum += dataArray[i];
          }
          const avg = sum / dataArray.length;
          this.volumeLevel = Math.min(100, Math.round((avg / 128) * 100));
  
          if (this.volumeLevel < 6) {
            this.waveBars = [4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 4];
          } else {
            const mult = this.volumeLevel / 100;
            this.waveBars = [
              Math.round(6 + (dataArray[0] || 20) * mult * 0.12),
              Math.round(8 + (dataArray[2] || 35) * mult * 0.15),
              Math.round(12 + (dataArray[4] || 60) * mult * 0.18),
              Math.round(18 + (dataArray[6] || 90) * mult * 0.22),
              Math.round(24 + (dataArray[8] || 110) * mult * 0.25),
              Math.round(20 + (dataArray[10] || 95) * mult * 0.22),
              Math.round(26 + (dataArray[12] || 120) * mult * 0.28),
              Math.round(22 + (dataArray[14] || 100) * mult * 0.24),
              Math.round(16 + (dataArray[16] || 80) * mult * 0.20),
              Math.round(20 + (dataArray[18] || 90) * mult * 0.22),
              Math.round(14 + (dataArray[20] || 60) * mult * 0.18),
              Math.round(10 + (dataArray[22] || 40) * mult * 0.15),
              Math.round(6 + (dataArray[24] || 25) * mult * 0.12),
              Math.round(4 + (dataArray[26] || 15) * mult * 0.10)
            ].map(h => Math.max(4, Math.min(32, h)));
          }
          this.animFrameId = requestAnimationFrame(updateWave);
        };
        this.animFrameId = requestAnimationFrame(updateWave);
      } catch(e) {
        console.warn('AudioContext visualizer error:', e);
      }
  
      try {
        this.recognition = new SpeechRec();
        this.recognition.lang = this.selectedLang;
        this.recognition.continuous = true;
        this.recognition.interimResults = true;
        this.interimText = '';
  
        this.recognition.onresult = (event) => {
          let interim = '';
          let finalTrans = '';
          for (let i = event.resultIndex; i < event.results.length; ++i) {
            if (event.results[i].isFinal) {
              finalTrans += event.results[i][0].transcript;
            } else {
              interim += event.results[i][0].transcript;
            }
          }
          if (finalTrans) {
            this.message = (this.message ? (this.message.trim() + ' ') : '') + finalTrans.trim();
            this.interimText = '';
          } else {
            this.interimText = interim;
          }
        };
  
        this.recognition.onerror = (event) => {
          console.warn('Speech recognition error:', event.error);
          if (event.error !== 'no-speech') {
            this.stopVoice();
          }
        };
  
        this.recognition.onend = () => {
          if (this.isRecording) {
            try { this.recognition.start(); } catch(e) {}
          }
        };
  
        this.recognition.start();
        this.isRecording = true;
      } catch(err) {
        console.error('Speech recognition failed to start:', err);
        this.stopVoice();
      }
    },
    stopVoice() {
      this.isRecording = false;
      if (this.animFrameId) {
        cancelAnimationFrame(this.animFrameId);
        this.animFrameId = null;
      }
      if (this.recognition) {
        try { this.recognition.stop(); } catch(e) {}
        this.recognition = null;
      }
      if (this.mediaStream) {
        try {
          this.mediaStream.getTracks().forEach(t => t.stop());
        } catch(e) {}
        this.mediaStream = null;
      }
      if (this.audioContext) {
        try { this.audioContext.close(); } catch(e) {}
        this.audioContext = null;
      }
      if (this.interimText) {
        this.message = (this.message ? (this.message.trim() + ' ') : '') + this.interimText.trim();
        this.interimText = '';
      }
      this.waveBars = [4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 4];
      this.volumeLevel = 0;
      this.$nextTick(() => {
        const inp = document.getElementById('ai-chat-input');
        if (inp) inp.focus();
      });
    },
    sendQuickPrompt(text) {
      if (!text) return;
      this.message = text;
      this.$nextTick(() => {
        const form = document.getElementById('ai-chat-form');
        if (form) {
          if (window.htmx) {
            htmx.trigger(form, 'submit');
          } else {
            form.submit();
          }
        }
      });
    }
  }));
});
