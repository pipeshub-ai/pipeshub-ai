(* Shapes and their measures. *)
open Format
type point = { x : float; y : float }

type shape

exception Degenerate of string

module Measure : sig
  val pi : float
  val area : shape -> float
end

val total : shape list -> float
val describe : shape -> unit
val check : shape -> unit
