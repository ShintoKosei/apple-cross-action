if (window.AppleCross) {
  window.AppleCross.getPlatformInfo().then((info) => {
    document.body.dataset.os = info.os;
  });
}
