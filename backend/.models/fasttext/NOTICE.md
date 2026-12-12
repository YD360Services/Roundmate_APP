# fastText language identification model

`lid.176.ftz` is the compressed fastText language-identification model for 176 languages, by Facebook AI Research.

- Source: https://fasttext.cc/docs/en/language-identification.html
  (download: https://dl.fbaipublicfiles.com/fasttext/supervised-models/lid.176.ftz)
- SHA-256: `8f3472cfe8738a7b6099e8e999c3cbfae0dcd15696aac7d7738a8039db603e83`
- Licence: Creative Commons Attribution-Share-Alike 3.0 (CC BY-SA 3.0),
  https://creativecommons.org/licenses/by-sa/3.0/. The file is unmodified.

Used by `app/services/document_profile.detect_language` (loaded lazily from `LANGID_MODEL_PATH`). If the file is
missing, a rules detector is used instead.

References:
- A. Joulin, E. Grave, P. Bojanowski, T. Mikolov, *Bag of Tricks for Efficient Text Classification* (2016)
- A. Joulin, E. Grave, P. Bojanowski, M. Douze, H. Jégou, T. Mikolov, *FastText.zip: Compressing text
  classification models* (2016)
