(() => {
      const scanButton = document.getElementById('mobile-scan-button');
      const closeButton = document.getElementById('mobile-scan-close');
      const panel = document.getElementById('mobile-scan-panel');
      const video = document.getElementById('mobile-scan-video');
      const queryInput = document.getElementById('asset-query');
      const scanMessage = document.getElementById('asset-scan-message');
      const cameraStatus = document.getElementById('asset-camera-status');
      const torchButton = document.getElementById('asset-scan-torch');
      if (!scanButton || !closeButton || !panel || !video || !queryInput) return;
      let scannerController = null;
      let facingMode = 'environment';
      let torchEnabled = false;

      const stopScanning = () => {
        if (scannerController) scannerController.stop();
        scannerController = null;
        torchEnabled = false;
        torchButton.hidden = true;
        torchButton.textContent = '开启手电筒';
        panel.hidden = true;
      };

      const startScanning = async () => {
        stopScanning();
        try {
          panel.hidden = false;
          cameraStatus.textContent = '正在启动摄像头';
          scannerController = await WarehouseScanner.start({
            video,
            facingMode,
            onStatus: (message) => { cameraStatus.textContent = message; },
            onResult: async (value) => {
              queryInput.value = value;
              await WarehouseScanner.feedback();
              stopScanning();
              queryInput.form.requestSubmit();
            },
          });
          torchButton.hidden = !scannerController.torchSupported;
        } catch (error) {
          stopScanning();
          scanMessage.textContent = WarehouseScanner.readableError(error);
        }
      };

      scanButton.addEventListener('click', startScanning);
      document.getElementById('asset-scan-switch').addEventListener('click', async () => {
        facingMode = facingMode === 'environment' ? 'user' : 'environment';
        await startScanning();
      });
      torchButton.addEventListener('click', async () => {
        try {
          torchEnabled = !torchEnabled;
          await scannerController.setTorch(torchEnabled);
          torchButton.textContent = torchEnabled ? '关闭手电筒' : '开启手电筒';
        } catch (error) {
          torchEnabled = false;
          scanMessage.textContent = WarehouseScanner.readableError(error);
        }
      });
      closeButton.addEventListener('click', stopScanning);
      window.addEventListener('pagehide', stopScanning);
    })();
